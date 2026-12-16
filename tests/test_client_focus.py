"""Per-client conversation focus (docs/reference/event-bus.md §11): coupled vs
pinned clients, focus-aware speaker selection and re-targeting,
``focus_refused``, create-without-activate, the per-conversation
identity endpoint and the ``conversation_created`` /
``conversation_identity`` / ``conversation_deleted`` events.

Run: uv run python -m unittest tests.test_client_focus -v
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
    _reassign_after_disconnect,
    _resolve_speaker,
    api,
    pinned_focus,
    retarget_after_switch,
    run_queued_turn,
)
from tests.test_bus_assign import _drain
from tests.test_conversation_agent_model import ModelsClient, make_secretary
from tests.test_midturn_switch import _Gate, _wait
from tests.test_session_sync import _bind_state, _make_secretary


def _hello(bus, client_id, kind="web", focus=None):
    q = bus.subscribe()
    meta = {"client": None, "client_id": None}
    msg = {"type": "hello", "client": kind, "client_id": client_id}
    if focus is not None:
        msg["focus"] = {"conversation": focus}
    _handle_client_msg(q, meta, msg)
    return q, meta


def _of(evs, type_, **match):
    return [
        e for e in evs
        if e["type"] == type_ and all(e.get(k) == v for k, v in match.items())
    ]


def _enc(ref):
    return ref.replace("#", "%23")


class _EchoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sec, self.runner, self.client = _make_secretary(Path(self.tmp.name))
        self.addCleanup(self.runner.close)
        self.addCleanup(self.sec.close)
        _bind_state(self.sec)
        self.sec.on_queued_turn = run_queued_turn
        self.sec.on_switch = retarget_after_switch
        self.sec.client_focus = pinned_focus
        self.gate = _Gate()
        self.client.echo_fn = self.gate
        self.bus = self.sec.bus
        self.watch = self.bus.subscribe()
        # Two conversations: x (background), y (server-current).
        self.x = self.sec.session_info().get("ref")
        self.y = self.sec.new_session()["ref"]
        _drain(self.watch)

    def events(self):
        return _drain(self.watch)


class FocusMessagesTest(_EchoCase):
    def test_hello_focus_pins_and_focus_null_couples(self):
        q, meta = _hello(self.bus, "webclient-a", focus=self.x)
        self.assertEqual(api.state.client_focus["webclient-a"], self.x)
        _handle_client_msg(q, meta, {"type": "focus", "conversation": None})
        self.assertIsNone(api.state.client_focus["webclient-a"])
        _handle_client_msg(q, meta, {"type": "focus", "conversation": self.x})
        self.assertEqual(api.state.client_focus["webclient-a"], self.x)
        # A hello without focus is a coupled client again.
        _hello(self.bus, "webclient-a")
        self.assertIsNone(api.state.client_focus["webclient-a"])

    def test_focus_is_canonicalized(self):
        q, meta = _hello(self.bus, "webclient-a")
        day, _, num = self.x.partition("#")
        _handle_client_msg(
            q, meta, {"type": "focus", "conversation": f"{day}/{int(num)}"}
        )
        self.assertEqual(api.state.client_focus["webclient-a"], self.x)

    def test_unknown_focus_is_refused_and_keeps_the_old_one(self):
        q, meta = _hello(self.bus, "webclient-a", focus=self.x)
        self.events()
        _handle_client_msg(
            q, meta, {"type": "focus", "conversation": "1999-01-01#001"}
        )
        refused = _of(self.events(), "focus_refused")
        self.assertEqual(len(refused), 1)
        self.assertEqual(refused[0]["client_id"], "webclient-a")
        self.assertEqual(refused[0]["conversation"], "1999-01-01#001")
        self.assertEqual(refused[0]["reason"], "unknown_conversation")
        self.assertEqual(api.state.client_focus["webclient-a"], self.x)

    def test_focus_map_is_bounded(self):
        from bluedirector import bus_runtime

        old = bus_runtime.FOCUS_MAX
        bus_runtime.FOCUS_MAX = 4
        self.addCleanup(setattr, bus_runtime, "FOCUS_MAX", old)
        for i in range(10):
            _hello(self.bus, f"webclient-{i}", focus=self.x)
        self.assertLessEqual(len(api.state.client_focus), 4)
        self.assertIn("webclient-9", api.state.client_focus)


class FocusSpeakerTest(_EchoCase):
    def test_user_prompt_in_pinned_conversation_targets_submitter(self):
        q, meta = _hello(self.bus, "webclient-a", focus=self.x)
        _handle_client_msg(
            q, meta,
            {"type": "prompt", "text": "hola x", "turn_id": "u1",
             "conversation": self.x},
        )
        self.gate.release("hola x")
        self.assertTrue(_wait(lambda: "u1" not in api.state.assignments))
        assign = _of(self.events(), "speech_assign", turn_id="u1")
        self.assertEqual([(e["target"], e["ref"]) for e in assign],
                         [("webclient-a", self.x)])
        self.assertEqual(self.sec.session_info().get("ref"), self.y)

    def test_automation_prefers_a_follower_of_its_conversation(self):
        _hello(self.bus, "webclient-a", focus=self.x)
        _hello(self.bus, "webclient-b")  # coupled → y
        _hello(self.bus, "blue-smart-1", "mobile")  # coupled → y
        api.state.last_active = "webclient-b"
        self.assertEqual(
            _resolve_speaker("task", "automation", None, self.x), "webclient-a"
        )
        self.assertEqual(
            _resolve_speaker("task", "automation", None, self.y), "webclient-b"
        )

    def test_automation_prefers_the_most_recent_in_that_conversation(self):
        qa, ma = _hello(self.bus, "webclient-a")
        qb, mb = _hello(self.bus, "blue-smart-1", "mobile")
        # The phone started a turn in y; the web client later started
        # one somewhere else (x) — the phone is y's freshest user.
        _announce_turn("p1", "blue-smart-1", "blue-smart-1", ref=self.y)
        _end_turn("p1")
        _announce_turn("w1", "webclient-a", "webclient-a", ref=self.x)
        _end_turn("w1")
        self.assertEqual(
            _resolve_speaker("task", "automation", None, self.y), "blue-smart-1"
        )

    def test_automation_in_unwatched_background_is_none_even_with_fallback(self):
        _hello(self.bus, "webclient-b")  # coupled → y
        api.state.speech_cfg = {"automation_fallback": "voice-server"}
        self.assertEqual(
            _resolve_speaker("task", "automation", None, self.x), "none"
        )
        _hello(self.bus, "voice-server", "voice")
        self.assertEqual(
            _resolve_speaker("task", "automation", None, self.x), "none"
        )

    def test_mac_button_prefers_a_web_follower(self):
        _hello(self.bus, "webclient-a", focus=self.x)
        self.assertEqual(
            _resolve_speaker("voice-server", "user", None, self.y),
            "none",  # no voice satellite: the Mac speaker isn't real
        )
        _hello(self.bus, "voice-server", "voice")
        self.assertEqual(
            _resolve_speaker("voice-server", "user", None, self.y),
            "voice-server",
        )
        _hello(self.bus, "webclient-b")
        self.assertEqual(
            _resolve_speaker("voice-server", "user", None, self.y),
            "webclient-b",
        )

    def test_focus_change_retargets_open_automated_turn(self):
        qa, ma = _hello(self.bus, "webclient-a", focus=self.x)
        qb, mb = _hello(self.bus, "webclient-b")  # coupled → y
        target = _announce_turn("ta", "task", None, "automation", ref=self.x)
        self.assertEqual(target, "webclient-a")
        self.events()
        # Unrelated focus change: target still valid, nothing emitted.
        _handle_client_msg(qb, mb, {"type": "focus", "conversation": self.y})
        self.assertEqual(_of(self.events(), "speech_assign"), [])
        # a re-couples (→ y): nobody watches x any more → none.
        _handle_client_msg(qa, ma, {"type": "focus", "conversation": None})
        evs = _of(self.events(), "speech_assign", turn_id="ta")
        self.assertEqual([e["target"] for e in evs], ["none"])
        # b pins x: the turn moves to b.
        _handle_client_msg(qb, mb, {"type": "focus", "conversation": self.x})
        evs = _of(self.events(), "speech_assign", turn_id="ta")
        self.assertEqual([e["target"] for e in evs], ["webclient-b"])
        _end_turn("ta")

    def test_switch_keeps_pinned_follower_and_user_turns(self):
        qa, ma = _hello(self.bus, "webclient-a", focus=self.y)
        _hello(self.bus, "webclient-b")  # coupled → y
        auto = _announce_turn("ta", "task", None, "automation", ref=self.y)
        self.assertIn(auto, ("webclient-a", "webclient-b"))
        _announce_turn("ub", "webclient-b", "webclient-b", ref=self.y)
        self.events()
        self.sec.resume(self.x)  # b now looks at x, a stays on y
        evs = _of(self.events(), "speech_assign")
        if auto == "webclient-b":
            self.assertEqual(
                [(e["turn_id"], e["target"]) for e in evs],
                [("ta", "webclient-a")],
            )
        else:
            self.assertEqual(evs, [])
        self.assertEqual(api.state.assignments["ub"]["target"], "webclient-b")
        _end_turn("ta")
        _end_turn("ub")

    def test_disconnect_moves_automated_turn_to_next_follower(self):
        _hello(self.bus, "webclient-a", focus=self.x)
        _hello(self.bus, "blue-smart-1", "mobile", focus=self.x)
        _announce_turn("u", "webclient-a", "webclient-a", ref=self.x)
        _end_turn("u")
        qa = [q for q, m in self.bus._subs.items()
              if m.get("client_id") == "webclient-a"][0]
        self.assertEqual(
            _announce_turn("ta", "task", None, "automation", ref=self.x),
            "webclient-a",
        )
        self.events()
        self.bus.unsubscribe(qa)
        _reassign_after_disconnect("webclient-a")
        evs = _of(self.events(), "speech_assign", turn_id="ta")
        self.assertEqual([e["target"] for e in evs], ["blue-smart-1"])
        _end_turn("ta")


class CreateAndDeleteTest(_EchoCase):
    def test_new_without_activation(self):
        http = TestClient(api)
        r = http.post("/conversations/new", json={"title": "side", "activate": False})
        self.assertEqual(r.status_code, 200, r.text)
        ref = r.json()["ref"]
        self.assertEqual(self.sec.session_info().get("ref"), self.y)
        self.assertNotIn(ref, self.sec._contexts)  # not left open
        evs = self.events()
        self.assertEqual(_of(evs, "conversation_changed"), [])
        created = _of(evs, "conversation_created")
        self.assertEqual(len(created), 1)
        self.assertEqual(
            (created[0]["ref"], created[0]["title"], created[0]["activate"]),
            (ref, "side", False),
        )
        # Listed and usable without a switch.
        rows = http.get("/conversations?recent=true").json()["conversations"]
        self.assertIn(ref, [e["ref"] for e in rows])
        q, meta = _hello(self.bus, "webclient-a", focus=ref)
        self.assertEqual(api.state.client_focus["webclient-a"], ref)
        _handle_client_msg(
            q, meta,
            {"type": "prompt", "text": "hi", "turn_id": "s1", "conversation": ref},
        )
        self.gate.release("hi")
        self.assertTrue(_wait(lambda: "s1" not in api.state.assignments))
        self.assertEqual(self.sec.session_info().get("ref"), self.y)
        texts = [e["text"] for e in self.sec.events(ref)["events"]
                 if e["type"] == "agent_message"]
        self.assertEqual(texts, ["re: hi"])

    def test_new_with_activation_still_switches(self):
        http = TestClient(api)
        r = http.post("/conversations/new", json={"title": "main"})
        ref = r.json()["ref"]
        self.assertEqual(self.sec.session_info().get("ref"), ref)
        evs = self.events()
        self.assertEqual(len(_of(evs, "conversation_changed", ref=ref)), 1)
        created = _of(evs, "conversation_created", ref=ref)
        self.assertEqual([e["activate"] for e in created], [True])

    def test_identity_of_a_background_conversation(self):
        http = TestClient(api)
        r = http.get(f"/conversations/{_enc(self.x)}/identity")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["ref"], self.x)
        self.assertEqual(body["day"], self.x.partition("#")[0])
        self.assertEqual(body["backend"], "blue-agent")
        self.assertFalse(body["active"])
        self.assertIn("server_time", body)
        self.assertEqual(self.sec.session_info().get("ref"), self.y)
        self.assertNotIn(self.x, self.sec._contexts)  # not opened
        cur = http.get(f"/conversations/{_enc(self.y)}/identity").json()
        self.assertTrue(cur["active"])
        self.assertEqual(
            http.get("/conversations/1999-01-01%23001/identity").status_code,
            404,
        )

    def test_delete_emits_conversation_deleted(self):
        http = TestClient(api)
        r = http.delete(f"/conversations/{_enc(self.x)}")
        self.assertEqual(r.status_code, 200, r.text)
        deleted = _of(self.events(), "conversation_deleted")
        self.assertEqual(
            [(e["ref"], e["current"]) for e in deleted], [(self.x, self.y)]
        )
        # A pinned client asking for it now is refused.
        q, meta = _hello(self.bus, "webclient-a", focus=self.x)
        self.assertIsNone(api.state.client_focus.get("webclient-a"))
        self.assertEqual(len(_of(self.events(), "focus_refused")), 1)

    def test_delete_current_switches_before_deleted(self):
        http = TestClient(api)
        r = http.delete(f"/conversations/{_enc(self.y)}")
        self.assertEqual(r.status_code, 200, r.text)
        evs = self.events()
        types = [e["type"] for e in evs
                 if e["type"] in ("conversation_changed", "conversation_deleted")]
        self.assertEqual(types[0], "conversation_changed")
        self.assertEqual(types[-1], "conversation_deleted")


class ToolSwitchFromRefTest(_EchoCase):
    """A tool-driven new/resume names the conversation it ran in
    (``from_ref``) so a client pinned there follows; UI/REST don't."""

    def test_tool_new_conversation_carries_from_ref(self):
        out = self.sec.run_tool("new_conversation", {}, conv=self.x)
        new = out["ref"]
        self.assertIn("note", out)
        evs = self.events()
        created = _of(evs, "conversation_created", ref=new)
        changed = _of(evs, "conversation_changed", ref=new)
        self.assertEqual([e.get("from_ref") for e in created], [self.x])
        self.assertEqual([e.get("from_ref") for e in changed], [self.x])

    def test_tool_resume_carries_from_ref(self):
        self.sec.run_tool("resume_conversation", {"ref": self.x}, conv=self.y)
        changed = _of(self.events(), "conversation_changed", ref=self.x)
        self.assertEqual([e.get("from_ref") for e in changed], [self.y])

    def test_ui_paths_have_no_from_ref(self):
        new = self.sec.new_session()["ref"]
        self.sec.resume(self.x)
        evs = self.events()
        for e in _of(evs, "conversation_created", ref=new) + _of(
            evs, "conversation_changed"
        ):
            self.assertNotIn("from_ref", e)
        r = TestClient(api).post("/conversations/new", json={})
        self.assertEqual(r.status_code, 200, r.text)
        evs = self.events()
        self.assertTrue(_of(evs, "conversation_created"))
        for e in _of(evs, "conversation_created") + _of(
            evs, "conversation_changed"
        ):
            self.assertNotIn("from_ref", e)


class DecoupledToolIsolationTest(_EchoCase):
    """A tool-driven new/resume asked by a DECOUPLED client is
    isolated to it (docs/reference/event-bus.md §11): the global conversation
    does not move — no ``conversation_changed``, no ``from_ref`` — and
    a ``focus_directive`` names only the requesting client."""

    def _held_turn(self, client_id, ref=None, kind="web", pin=True):
        """Hello ``client_id`` (pinned to ``ref`` — ``pin=False``
        couples it) and start a gated turn from it in ``ref``."""
        ref = ref or self.x
        q, meta = _hello(
            self.bus, client_id, kind, focus=ref if pin else None
        )
        _handle_client_msg(
            q, meta,
            {"type": "prompt", "text": "held", "turn_id": "u1",
             "conversation": ref},
        )
        self.assertTrue(_wait(lambda: "held" in self.gate.started))
        self.events()

    def _finish(self, turn_id="u1", text="held"):
        """Release the gated turn and wait for it to end."""
        self.gate.release(text)
        self.assertTrue(
            _wait(lambda: turn_id not in api.state.assignments)
        )

    def test_new_conversation_isolated_to_the_pinned_requester(self):
        self._held_turn("webclient-a")
        out = self.sec.run_tool(
            "new_conversation", {"title": "priv"}, conv=self.x
        )
        new = out["ref"]
        self.assertIn("requesting client", out["note"])
        self.assertEqual(self.sec.session_info().get("ref"), self.y)  # did not move
        evs = self.events()
        self.assertEqual(_of(evs, "conversation_changed"), [])
        created = _of(evs, "conversation_created", ref=new)
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0]["activate"])
        self.assertNotIn("from_ref", created[0])
        dirs = _of(evs, "focus_directive")
        self.assertEqual(
            [(e["client_id"], e["ref"], e["title"]) for e in dirs],
            [("webclient-a", new, "priv")],
        )
        self._finish()

    def test_resume_isolated_validates_without_switching(self):
        self._held_turn("webclient-a")
        out = self.sec.run_tool(
            "resume_conversation", {"ref": self.x}, conv=self.x
        )
        self.assertEqual(out["ref"], self.x)
        self.assertIn("requesting client", out["note"])
        evs = self.events()
        self.assertEqual(_of(evs, "conversation_changed"), [])
        dirs = _of(evs, "focus_directive")
        self.assertEqual(
            [(e["client_id"], e["ref"]) for e in dirs],
            [("webclient-a", self.x)],
        )
        # An unknown ref gets the same error shape as the global path.
        bad = self.sec.run_tool(
            "resume_conversation", {"ref": "1999-01-01#001"}, conv=self.x
        )
        self.assertIn("unknown conversation", bad["error"])
        self.assertEqual(_of(self.events(), "focus_directive"), [])
        self._finish()

    def test_mobile_requester_is_isolated_too(self):
        self._held_turn("phone-1", kind="mobile")
        out = self.sec.run_tool("new_conversation", {}, conv=self.x)
        dirs = _of(self.events(), "focus_directive")
        self.assertEqual(
            [(e["client_id"], e["ref"]) for e in dirs],
            [("phone-1", out["ref"])],
        )
        self.assertEqual(self.sec.session_info().get("ref"), self.y)
        self._finish()

    def test_pinned_on_the_server_current_is_still_isolated(self):
        self._held_turn("webclient-a", ref=self.y)
        out = self.sec.run_tool("new_conversation", {}, conv=self.y)
        self.assertNotEqual(out["ref"], self.y)
        self.assertEqual(self.sec.session_info().get("ref"), self.y)
        dirs = _of(self.events(), "focus_directive")
        self.assertEqual(
            [(e["client_id"], e["ref"]) for e in dirs],
            [("webclient-a", out["ref"])],
        )
        self._finish()

    def test_coupled_requester_keeps_the_global_path(self):
        self._held_turn("webclient-a", pin=False)
        out = self.sec.run_tool(
            "new_conversation", {"title": "glob"}, conv=self.x
        )
        self.assertEqual(self.sec.session_info().get("ref"), out["ref"])
        evs = self.events()
        self.assertEqual(_of(evs, "focus_directive"), [])
        changed = _of(evs, "conversation_changed", ref=out["ref"])
        self.assertEqual([e.get("from_ref") for e in changed], [self.x])
        self._finish()

    def test_voice_turn_keeps_the_global_path(self):
        self._held_turn("voice-server", kind="voice", pin=False)
        out = self.sec.run_tool("new_conversation", {}, conv=self.x)
        self.assertEqual(self.sec.session_info().get("ref"), out["ref"])
        self.assertEqual(_of(self.events(), "focus_directive"), [])
        self._finish()

    def test_automation_source_keeps_the_global_path(self):
        # Even when the source string matches a pinned client's key:
        # the turn's kind decides, not the name.
        _hello(self.bus, "task", kind="mobile", focus=self.x)
        self.sec.submit(
            "auto held", "task", turn_id="a1",
            source_kind="automation", conversation=self.x,
        )
        self.assertTrue(_wait(lambda: "auto held" in self.gate.started))
        self.events()
        out = self.sec.run_tool("new_conversation", {}, conv=self.x)
        self.assertEqual(self.sec.session_info().get("ref"), out["ref"])
        self.assertEqual(_of(self.events(), "focus_directive"), [])
        self._finish("a1", "auto held")


class LeaderCoupleTest(_EchoCase):
    """Re-coupling with ``current`` (docs/reference/event-bus.md §11): no other
    coupled follower → the global conversation moves to the client's;
    otherwise the client follows the global one."""

    def _couple(self, q, meta, current):
        _handle_client_msg(
            q, meta, {"type": "focus", "conversation": None, "current": current}
        )

    def test_lone_coupler_leads(self):
        q, meta = _hello(self.bus, "webclient-a", focus=self.x)
        self._couple(q, meta, self.x)
        self.assertEqual(self.bus.ref, self.x)
        self.assertIsNone(api.state.client_focus["webclient-a"])
        self.assertTrue(_of(self.events(), "conversation_changed", ref=self.x))

    def test_another_coupled_follower_blocks_leadership(self):
        _hello(self.bus, "mobile-b", kind="mobile")  # coupled
        q, meta = _hello(self.bus, "webclient-a", focus=self.x)
        self._couple(q, meta, self.x)
        self.assertEqual(self.bus.ref, self.y)
        self.assertFalse(_of(self.events(), "conversation_changed"))

    def test_pinned_others_and_voice_do_not_block(self):
        _hello(self.bus, "voice-server", kind="voice")
        _hello(self.bus, "webclient-b", focus=self.y)  # decoupled
        q, meta = _hello(self.bus, "webclient-a", focus=self.x)
        self._couple(q, meta, self.x)
        self.assertEqual(self.bus.ref, self.x)

    def test_disconnected_follower_does_not_block(self):
        qb, _ = _hello(self.bus, "webclient-b")
        self.bus.unsubscribe(qb)
        q, meta = _hello(self.bus, "webclient-a", focus=self.x)
        self._couple(q, meta, self.x)
        self.assertEqual(self.bus.ref, self.x)

    def test_couple_without_current_or_on_current_is_unchanged(self):
        q, meta = _hello(self.bus, "webclient-a", focus=self.x)
        _handle_client_msg(q, meta, {"type": "focus", "conversation": None})
        self.assertEqual(self.bus.ref, self.y)
        q2, meta2 = _hello(self.bus, "webclient-c", focus=self.x)
        self.bus.unsubscribe(q)
        self._couple(q2, meta2, self.y)
        self.assertEqual(self.bus.ref, self.y)
        self.assertFalse(_of(self.events(), "conversation_changed"))

    def test_fresh_hello_never_leads(self):
        _hello(self.bus, "webclient-a")
        self.assertEqual(self.bus.ref, self.y)


class AgentIdentityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fake = ModelsClient()
        self.sec = make_secretary(Path(self.tmp.name), client=self.fake)
        self.addCleanup(self.sec.close)
        api.state.secretary = self.sec
        api.state.sessions = self.sec.store
        self.q = self.sec.bus.subscribe()

    def _events(self):
        return _drain(self.q)

    def test_identity_without_switching(self):
        a = self.sec.new_session("A", agent="claude", model="opus")["ref"]
        self.sec.respond("hola")  # binds claude-001
        b = self.sec.new_session(
            "B", agent="devin", model="gpt-x", activate=False
        )["ref"]
        self.assertEqual(self.sec.session_info().get("ref"), a)
        http = TestClient(api)
        ib = http.get(f"/conversations/{_enc(b)}/identity").json()
        self.assertEqual(
            (ib["title"], ib["agent"], ib["model"], ib["blue_id"], ib["active"]),
            ("B", "devin", "gpt-x", None, False),
        )
        self.sec.resume(b)
        ia = http.get(f"/conversations/{_enc(a)}/identity").json()
        self.assertNotIn(a, self.sec._contexts)
        self.assertEqual(
            (ia["title"], ia["agent"], ia["model"], ia["blue_id"], ia["active"]),
            ("A", "claude", "opus", "claude-001", False),
        )
        self.assertEqual(ia["default_agent"], "devin")

    def test_identity_events(self):
        a = self.sec.new_session("A")["ref"]
        b = self.sec.new_session("B", activate=False)["ref"]
        self._events()
        self.sec.set_conversation_choice(b, agent="claude")
        evs = _of(self._events(), "conversation_identity")
        self.assertEqual([(e["ref"], e["agent"]) for e in evs], [(b, "claude")])
        self.sec.respond("hola")
        evs = _of(self._events(), "conversation_identity")
        self.assertEqual(len(evs), 1)
        self.assertEqual((evs[0]["ref"], evs[0]["blue_id"]), (a, "devin-001"))


if __name__ == "__main__":
    unittest.main()
