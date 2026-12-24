"""Secretary bus contract (docs/reference/event-bus.md): presence, stamped
sources, speaker selection per source, automated turns, the hello_ack
snapshot, no replay, and the REST catch-up endpoint.

Run: uv run python -m unittest tests.test_bus_assign -v
"""

import os

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
import time
import unittest
from collections import OrderedDict
from types import SimpleNamespace

from fastapi.testclient import TestClient

from bluedirector.events import EventBus
from bluedirector.server import (
    _announce_turn,
    _end_turn,
    _handle_client_msg,
    _presence,
    _reassign_after_disconnect,
    _resolve_speaker,
    _stamped_source,
    _submit_prompt,
    api,
    publish_spontaneous,
    run_automated_turn,
)


class _FakeSecretary:
    """Drains respond_stream instantly — turns complete without any
    LLM. ``events`` serves a fixed stored history for REST tests."""

    last_turn_interrupted = False

    def __init__(self, stored=None):
        self.calls = []
        self.stored = stored or []

    def respond_stream(
        self, text, source, turn_id=None, source_kind="user", mentions=None
    ):
        self.calls.append((text, source, turn_id, source_kind))
        return iter(())

    def session_info(self):
        return {"ref": "2026-11-17#001", "title": "T", "backend": "echo"}

    def events(self, ref, after=None, before=None, limit=200, kinds=None):
        if ref not in ("current", "2026-11-17#001"):
            raise KeyError(ref)
        evs = [e for e in self.stored if kinds is None or e["type"] in kinds]
        if after is not None:
            chosen = [e for e in evs if e["id"] > after]
            return {"ref": "2026-11-17#001", "events": chosen[:limit], "has_more": len(chosen) > limit}
        if before is not None:
            evs = [e for e in evs if e["id"] < before]
        return {"ref": "2026-11-17#001", "events": evs[-limit:], "has_more": len(evs) > limit}

    def interrupt(self):
        return False

    def reply_lang(self, text):
        return {"lang": "en"}


def _fresh_state(secretary=None):
    api.state.bus = EventBus()
    api.state.assignments = {}
    api.state.speak_muted = False
    api.state.last_active = None
    api.state.speech_cfg = {}
    api.state.client_focus = OrderedDict()
    api.state.client_activity = OrderedDict()
    api.state.conversation_activity = OrderedDict()
    api.state.secretary = secretary or _FakeSecretary()


def _drain(q):
    """Every event queued so far, as dicts."""
    out = []
    while not q.empty():
        out.append(q.get_nowait().to_dict())
    return out


def _client(bus, client_id, kind="web"):
    """Subscribe a client and hello it."""
    q = bus.subscribe()
    meta = {"client": None, "client_id": None}
    _handle_client_msg(q, meta, {"type": "hello", "client": kind, "client_id": client_id})
    _drain(q)  # the client_presence join announcement
    return q, meta


def _wait(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.01)


class StampedSourceTest(unittest.TestCase):
    def test_voice_producer(self):
        self.assertEqual(
            _stamped_source({"client": "voice", "client_id": "voice-server"}),
            "voice-server",
        )

    def test_web_client(self):
        self.assertEqual(
            _stamped_source({"client": "web", "client_id": "webclient-9f2c"}),
            "webclient-9f2c",
        )

    def test_web_client_bare_id_gets_prefix(self):
        self.assertEqual(
            _stamped_source({"client": "web", "client_id": "9f2c"}),
            "webclient-9f2c",
        )

    def test_mobile_client_keeps_its_id(self):
        self.assertEqual(
            _stamped_source({"client": "mobile", "client_id": "blue-smart-1"}),
            "blue-smart-1",
        )


class PresenceTest(unittest.TestCase):
    def setUp(self):
        _fresh_state()

    def test_counts_by_kind(self):
        _client(api.state.bus, "webclient-a")
        _client(api.state.bus, "voice-server", "voice")
        _client(api.state.bus, "blue-smart-1", "mobile")
        self.assertEqual(_presence(), {"web": 1, "voice": 1, "mobile": 1})

    def test_join_emits_client_presence_with_last_active(self):
        watcher = api.state.bus.subscribe()
        api.state.last_active = "blue-smart-1"
        _client(api.state.bus, "webclient-a")
        ev = [e for e in _drain(watcher) if e["type"] == "client_presence"][-1]
        self.assertEqual(ev["web"], 1)
        self.assertEqual(ev["last_active"], "blue-smart-1")


class ResolveSpeakerTest(unittest.TestCase):
    """§4.2 of the contract, rule by rule."""

    def setUp(self):
        _fresh_state()

    def test_mute_forces_none(self):
        _client(api.state.bus, "webclient-a")
        api.state.speak_muted = True
        self.assertEqual(_resolve_speaker("webclient-a", "user", "webclient-a"), "none")
        self.assertEqual(_resolve_speaker("task", "automation", None), "none")

    def test_client_turn_goes_to_its_client(self):
        self.assertEqual(_resolve_speaker("blue-smart-1", "user", "blue-smart-1"), "blue-smart-1")

    def test_client_turn_stays_with_a_dropped_client(self):
        # Not connected: it catches up on reconnect.
        self.assertEqual(_resolve_speaker("webclient-x", "user", "webclient-x"), "webclient-x")

    def test_mac_button_prefers_a_web_client(self):
        # No voice satellite connected: "voice-server" isn't a real
        # speaker — the Mac button turns mute instead.
        self.assertEqual(_resolve_speaker("voice-server", "user", None), "none")
        _client(api.state.bus, "voice-server", "voice")
        self.assertEqual(_resolve_speaker("voice-server", "user", None), "voice-server")
        _client(api.state.bus, "webclient-a")
        self.assertEqual(_resolve_speaker("voice-server", "user", None), "webclient-a")

    def test_http_caller_is_none(self):
        _client(api.state.bus, "webclient-a")
        self.assertEqual(_resolve_speaker("cli", "user", None), "none")

    def test_automation_goes_to_the_last_active_connected_client(self):
        _client(api.state.bus, "webclient-a")
        _client(api.state.bus, "blue-smart-1", "mobile")
        api.state.last_active = "blue-smart-1"
        self.assertEqual(_resolve_speaker("task", "automation", None), "blue-smart-1")

    def test_automation_moves_to_a_follower_when_the_last_active_left(self):
        _client(api.state.bus, "webclient-a")
        api.state.last_active = "blue-smart-1"  # not connected
        # A connected client following the conversation takes it.
        self.assertEqual(_resolve_speaker("task", "automation", None), "webclient-a")

    def test_automation_falls_back_when_nobody_follows(self):
        api.state.last_active = "blue-smart-1"  # not connected
        self.assertEqual(_resolve_speaker("task", "automation", None), "none")
        api.state.speech_cfg = {"automation_fallback": "voice-server"}
        # The voice-server fallback clamps to none while no voice
        # satellite is connected.
        self.assertEqual(_resolve_speaker("task", "automation", None), "none")
        _client(api.state.bus, "voice-server", "voice")
        self.assertEqual(_resolve_speaker("task", "automation", None), "voice-server")

    def test_unknown_fallback_is_none(self):
        api.state.speech_cfg = {"automation_fallback": "everyone"}
        self.assertEqual(_resolve_speaker("task", "automation", None), "none")


class AssignmentLifecycleTest(unittest.TestCase):
    def setUp(self):
        _fresh_state()

    def test_announce_emits_speech_assign_with_source(self):
        watcher = api.state.bus.subscribe()
        target = _announce_turn("t1", "blue-smart-1", "blue-smart-1")
        self.assertEqual(target, "blue-smart-1")
        ev = [e for e in _drain(watcher) if e["type"] == "speech_assign"][0]
        self.assertEqual(
            {k: ev[k] for k in ("turn_id", "target", "source", "source_kind")},
            {"turn_id": "t1", "target": "blue-smart-1", "source": "blue-smart-1", "source_kind": "user"},
        )

    def test_a_client_turn_makes_it_last_active(self):
        _announce_turn("t1", "blue-smart-1", "blue-smart-1")
        self.assertEqual(api.state.last_active, "blue-smart-1")
        _announce_turn("t2", "voice-server", None)
        self.assertEqual(api.state.last_active, "voice-server")
        _announce_turn("t3", "cli", None)  # HTTP caller: no client
        self.assertEqual(api.state.last_active, "voice-server")
        _announce_turn("t4", "task", None, "automation")
        self.assertEqual(api.state.last_active, "voice-server")

    def test_turn_end_clears_assignment(self):
        watcher = api.state.bus.subscribe()
        _announce_turn("t1", "blue-smart-1", "blue-smart-1")
        _end_turn("t1")
        self.assertEqual(api.state.assignments, {})
        end = [e for e in _drain(watcher) if e["type"] == "turn_end"][0]
        self.assertEqual(end["source_kind"], "user")

    def test_stt_rides_speech_assign_and_turn_end(self):
        """A forwarded take's engine fields (``stt``) reach the turn's
        announce and its stored close — the take's engine surface."""
        watcher = api.state.bus.subscribe()
        stt = {"engine": "groq", "fallback_from": "stt-service"}
        _announce_turn("t1", "blue-smart-1", "blue-smart-1", stt=stt)
        _end_turn("t1")
        evs = _drain(watcher)
        assign = [e for e in evs if e["type"] == "speech_assign"][0]
        end = [e for e in evs if e["type"] == "turn_end"][0]
        self.assertEqual(assign["stt"], stt)
        self.assertEqual(end["stt"], stt)

    def test_no_stt_leaves_events_untouched(self):
        watcher = api.state.bus.subscribe()
        _announce_turn("t1", "blue-smart-1", "blue-smart-1")
        _end_turn("t1")
        evs = _drain(watcher)
        assign = [e for e in evs if e["type"] == "speech_assign"][0]
        end = [e for e in evs if e["type"] == "turn_end"][0]
        self.assertNotIn("stt", assign)
        self.assertNotIn("stt", end)

    def test_submit_prompt_stt_reaches_the_turn_events(self):
        """``_submit_prompt``'s ``stt`` kwarg — the forwarded-take
        hook — lands on the turn's ``speech_assign``/``turn_end``."""
        watcher = api.state.bus.subscribe()
        _submit_prompt(
            "hola", "webclient-a", "t-stt", "webclient-a",
            stt={"engine": "groq"},
        )
        _wait(lambda: api.state.secretary.calls)
        _wait(lambda: not api.state.assignments)
        evs = _drain(watcher)
        assign = [e for e in evs if e["type"] == "speech_assign"][0]
        end = [e for e in evs if e["type"] == "turn_end"][0]
        self.assertEqual(assign["stt"], {"engine": "groq"})
        self.assertEqual(end["stt"], {"engine": "groq"})

    def test_a_dropped_client_keeps_its_own_turn(self):
        _client(api.state.bus, "webclient-a")
        _announce_turn("t1", "webclient-a", "webclient-a")
        watcher = api.state.bus.subscribe()
        _reassign_after_disconnect("webclient-a")
        self.assertEqual(api.state.assignments["t1"]["target"], "webclient-a")
        self.assertFalse([e for e in _drain(watcher) if e["type"] == "speech_assign"])

    def test_an_automated_turn_moves_when_its_speaker_drops(self):
        q_phone, meta = _client(api.state.bus, "blue-smart-1", "mobile")
        api.state.last_active = "blue-smart-1"
        _announce_turn("t1", "task", None, "automation")
        api.state.bus.unsubscribe(q_phone)
        api.state.speech_cfg = {"automation_fallback": "voice-server"}
        _client(api.state.bus, "voice-server", "voice")
        watcher = api.state.bus.subscribe()
        _reassign_after_disconnect("blue-smart-1")
        ev = [e for e in _drain(watcher) if e["type"] == "speech_assign"][0]
        self.assertEqual(ev["target"], "voice-server")

    def test_emit_message_publishes_event(self):
        watcher = api.state.bus.subscribe()
        q, meta = _client(api.state.bus, "voice-server", "voice")
        _handle_client_msg(q, meta, {"type": "emit", "event": {"type": "voice.button_press", "action": "toggle"}})
        evs = [e for e in _drain(watcher) if e["type"] == "voice.button_press"]
        self.assertEqual(evs[0]["action"], "toggle")


class PromptSourceTest(unittest.TestCase):
    def setUp(self):
        _fresh_state()

    def _prompt(self, q, meta, **msg):
        _handle_client_msg(q, meta, {"type": "prompt", "text": "hola", **msg})
        _wait(lambda: api.state.secretary.calls)
        return api.state.secretary.calls[-1]

    def test_web_prompt_is_its_own_source(self):
        q, meta = _client(api.state.bus, "webclient-a")
        self.assertEqual(self._prompt(q, meta, turn_id="t1")[1:], ("webclient-a", "t1", "user"))

    def test_voice_peer_submits_on_behalf_of_a_client(self):
        watcher = api.state.bus.subscribe()
        q, meta = _client(api.state.bus, "voice-server", "voice")
        call = self._prompt(q, meta, turn_id="t1", on_behalf_of="blue-smart-1")
        self.assertEqual(call[1], "blue-smart-1")
        # The fake turn finishes on its thread; the assignment came first.
        _wait(lambda: not api.state.assignments)
        assign = [e for e in _drain(watcher) if e["type"] == "speech_assign"][0]
        self.assertEqual(assign["target"], "blue-smart-1")
        self.assertEqual(api.state.last_active, "blue-smart-1")

    def test_web_peer_cannot_speak_for_others(self):
        q, meta = _client(api.state.bus, "webclient-a")
        call = self._prompt(q, meta, on_behalf_of="blue-smart-1")
        self.assertEqual(call[1], "webclient-a")


class AutomatedTurnTest(unittest.TestCase):
    def setUp(self):
        _fresh_state()

    def test_run_automated_turn(self):
        _client(api.state.bus, "blue-smart-1", "mobile")
        api.state.last_active = "blue-smart-1"
        watcher = api.state.bus.subscribe()
        turn_id = run_automated_turn("[System note: done]", "task")
        self.assertEqual(api.state.secretary.calls[-1], ("[System note: done]", "task", turn_id, "automation"))
        evs = _drain(watcher)
        assign = [e for e in evs if e["type"] == "speech_assign"][0]
        self.assertEqual((assign["target"], assign["source_kind"]), ("blue-smart-1", "automation"))
        self.assertEqual(evs[-1]["type"], "turn_end")

    def test_spontaneous_messages_are_their_own_turn(self):
        watcher = api.state.bus.subscribe()
        publish_spontaneous(["late one", "late two"])
        evs = _drain(watcher)
        self.assertEqual([e["type"] for e in evs], ["speech_assign", "agent_message", "agent_message", "turn_end"])
        self.assertEqual({e["turn_id"] for e in evs}, {evs[0]["turn_id"]})
        self.assertEqual(evs[1]["source"], "agent")
        self.assertEqual(evs[1]["source_kind"], "automation")

    def test_spontaneous_bare_quiet_emits_nothing(self):
        watcher = api.state.bus.subscribe()
        publish_spontaneous(["__QUIET__"])
        self.assertEqual(_drain(watcher), [])

    def test_spontaneous_quiet_body_is_flagged(self):
        watcher = api.state.bus.subscribe()
        publish_spontaneous(["__QUIET__  note to self ", "__QUIET__", "loud"])
        msgs = [e for e in _drain(watcher) if e["type"] == "agent_message"]
        self.assertEqual([m["text"] for m in msgs], ["note to self", "loud"])
        self.assertTrue(msgs[0]["quiet"])
        self.assertNotIn("quiet", msgs[1])

    def test_spontaneous_accepts_classified_pairs(self):
        watcher = api.state.bus.subscribe()
        publish_spontaneous([("waiting", True)])
        msgs = [e for e in _drain(watcher) if e["type"] == "agent_message"]
        self.assertEqual(msgs[0]["text"], "waiting")
        self.assertTrue(msgs[0]["quiet"])

    def test_agent_notice_is_announced_as_an_agent_turn(self):
        # The runner's on_agent_notice wiring (server.py) routes the
        # end-of-turn notice through publish_spontaneous: an announced
        # "agent" turn in the dispatch's own conversation — spoken by
        # the assigned renderer, rendered as agent_message by clients.
        watcher = api.state.bus.subscribe()
        d = SimpleNamespace(conversation="2026-11-17#001")
        on_agent_notice = (
            lambda d, text: publish_spontaneous(
                [text], ref=d.conversation
            )
        )
        on_agent_notice(d, "The devin agent on proj failed: boom.")
        evs = _drain(watcher)
        self.assertEqual(
            [e["type"] for e in evs],
            ["speech_assign", "agent_message", "turn_end"],
        )
        self.assertEqual(evs[1]["source"], "agent")
        self.assertEqual(evs[1]["source_kind"], "automation")
        self.assertEqual(evs[1]["ref"], "2026-11-17#001")
        self.assertEqual(
            evs[1]["text"], "The devin agent on proj failed: boom."
        )


class SystemNoteTest(unittest.TestCase):
    """`system_note` — producer-only intake of infrastructure events as
    automated turns (docs/reference/event-bus.md §4)."""

    def setUp(self):
        _fresh_state()

    def test_producer_note_runs_an_automated_turn(self):
        q, meta = _client(api.state.bus, "sms-client", "sms-client")
        watcher = api.state.bus.subscribe()
        _handle_client_msg(q, meta, {
            "type": "system_note",
            "text": "[System note: SMS delivery failure — to=+549, attempts=4, error=radio_off. Message preview: hi]",
            "turn_id": "smsr12345",
        })
        _wait(lambda: api.state.secretary.calls)
        _wait(lambda: not api.state.assignments)
        self.assertEqual(
            api.state.secretary.calls[-1],
            ("[System note: SMS delivery failure — to=+549, attempts=4, error=radio_off. Message preview: hi]",
             "sms-client", "smsr12345", "automation"),
        )
        evs = _drain(watcher)
        assign = [e for e in evs if e["type"] == "speech_assign"][0]
        self.assertEqual(assign["source"], "sms-client")
        self.assertEqual(assign["source_kind"], "automation")

    def test_note_rides_the_conversation_queue(self):
        # A secretary with a real submit(): the note queues like a
        # prompt — automation source_kind, no submitter.
        submitted = []

        class QueueingSecretary(_FakeSecretary):
            def submit(self, text, source, turn_id=None,
                       source_kind="user", conversation=None, extra=None):
                submitted.append(
                    (text, source, turn_id, source_kind, conversation,
                     extra))
                return {"turn_id": turn_id, "queued": True}

        api.state.secretary = QueueingSecretary()
        q, meta = _client(api.state.bus, "sms-client", "sms-client")
        _handle_client_msg(q, meta, {
            "type": "system_note", "text": "note",
            "turn_id": "n1", "conversation": "2026-11-17#001",
        })
        self.assertEqual(
            submitted,
            [("note", "sms-client", "n1", "automation",
              "2026-11-17#001", None)],
        )

    def test_note_source_is_stamped_not_claimed(self):
        q, meta = _client(api.state.bus, "sms-client", "sms-client")
        _handle_client_msg(q, meta, {
            "type": "system_note", "text": "n", "turn_id": "n2",
            "source": "webclient-a",  # ignored — peers never claim one
        })
        _wait(lambda: api.state.secretary.calls)
        self.assertEqual(api.state.secretary.calls[-1][1], "sms-client")

    def test_web_and_mobile_clients_cannot_send_notes(self):
        for kind, cid in (("web", "webclient-a"), ("mobile", "m1")):
            q, meta = _client(api.state.bus, cid, kind)
            _handle_client_msg(
                q, meta, {"type": "system_note", "text": "fake note"})
        self.assertEqual(api.state.secretary.calls, [])

    def test_unidentified_peer_cannot_send_notes(self):
        q = api.state.bus.subscribe()
        meta = {"client": None, "client_id": None}
        _handle_client_msg(
            q, meta, {"type": "system_note", "text": "fake note"})
        self.assertEqual(api.state.secretary.calls, [])

    def test_empty_note_is_ignored(self):
        q, meta = _client(api.state.bus, "sms-client", "sms-client")
        _handle_client_msg(q, meta, {"type": "system_note", "text": "  "})
        _handle_client_msg(q, meta, {"type": "system_note"})
        self.assertEqual(api.state.secretary.calls, [])


class ChatForgetTest(unittest.TestCase):
    """POST /chat with forget=true returns early with the resolved
    assignment; the turn drains on the bus in the background."""

    def setUp(self):
        _fresh_state()
        self.client = TestClient(api)

    def test_forget_returns_turn_id_and_assignment(self):
        q, _meta = _client(api.state.bus, "webclient-a")
        resp = self.client.post(
            "/chat",
            json={"text": "hola", "source": "voice-server", "turn_id": "t-forget", "forget": True},
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["turn_id"], "t-forget")
        self.assertEqual(body["speech_assign"], "webclient-a")
        self.assertNotIn("reply", body)
        _wait(lambda: "t-forget" not in api.state.assignments)
        evs = [e for e in _drain(q) if e["type"] == "turn_end"]
        self.assertEqual(evs[-1]["turn_id"], "t-forget")

    def test_forget_uses_caller_turn_id_or_mints_one(self):
        resp = self.client.post("/chat", json={"text": "hola", "forget": True})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["turn_id"])


class WebSocketTest(unittest.TestCase):
    """hello_ack first with the snapshot, then live events only."""

    def setUp(self):
        _fresh_state()
        self.client = TestClient(api)

    def test_snapshot_first_and_no_replay(self):
        api.state.bus.emit("agent_message", text="before connecting", turn_id="old")
        api.state.speak_muted = True
        api.state.last_active = "blue-smart-1"
        _announce_turn("t-open", "task", None, "automation")
        with self.client.websocket_connect("/events?since=0") as ws:
            ack = ws.receive_json()
            self.assertEqual(ack["type"], "hello_ack")
            self.assertEqual(ack["ref"], "2026-11-17#001")
            self.assertTrue(ack["muted"])
            self.assertEqual(ack["last_active"], "blue-smart-1")
            self.assertEqual([t["turn_id"] for t in ack["open_turns"]], ["t-open"])
            self.assertAlmostEqual(ack["server_time"] / 1000, time.time(), delta=5)
            ws.send_json({"type": "hello", "client": "web", "client_id": "webclient-z"})
            live = ws.receive_json()
            # The first thing after the snapshot is the join, not history.
            self.assertEqual(live["type"], "client_presence")
            self.assertGreater(live["id"], ack["id"])


class RestEventsTest(unittest.TestCase):
    def setUp(self):
        stored = [{"id": i, "type": t, "ref": "2026-11-17#001"} for i, t in [
            (10, "user_message"), (20, "agent_message"), (30, "turn_end"),
            (40, "user_message"), (50, "journal"), (60, "agent_message"),
        ]]
        _fresh_state(_FakeSecretary(stored))
        self.client = TestClient(api)

    def ids(self, **params):
        resp = self.client.get("/conversations/current/events", params=params)
        self.assertEqual(resp.status_code, 200, resp.text)
        return [e["id"] for e in resp.json()["events"]], resp.json()["has_more"]

    def test_after(self):
        self.assertEqual(self.ids(after=0), ([10, 20, 30, 40, 50, 60], False))
        self.assertEqual(self.ids(after=30, limit=2), ([40, 50], True))

    def test_before_and_latest_page(self):
        self.assertEqual(self.ids(limit=2), ([50, 60], True))
        self.assertEqual(self.ids(before=40, limit=2), ([20, 30], True))

    def test_kinds(self):
        self.assertEqual(self.ids(after=0, kinds="agent_message")[0], [20, 60])

    def test_both_directions_is_an_error(self):
        resp = self.client.get("/conversations/current/events", params={"after": 1, "before": 2})
        self.assertEqual(resp.status_code, 400)

    def test_unknown_ref(self):
        resp = self.client.get("/conversations/nope/events")
        self.assertEqual(resp.status_code, 404)


if __name__ == "__main__":
    unittest.main()
