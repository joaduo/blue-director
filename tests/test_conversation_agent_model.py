"""Per-conversation secretary agent + model: AgentChat overrides,
the persisted ``{agent, model, blue_id}`` meta records, resume
rebinding after a restart, validation (unknown agent, invalid model,
testing backends), the parallel-conversation shape, the
``new_conversation`` tool and the REST surface
(``POST /conversations/new``, ``GET /secretary/models``).

Run: uv run python -m unittest tests.test_conversation_agent_model -v
"""

import os

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from bluedirector.agent_chat import AgentChat, chat_agent_model, chat_blue_id
from bluedirector.sidecar_client import BlueApiError
from bluedirector.conversation import Conversation
from bluedirector.events import EventBus
from bluedirector.secretary import (
    ConversationChoiceError,
    ModeConflictError,
    Secretary,
)
from bluedirector.server import api
from bluedirector.sessions import SessionStore
from tests.test_agent_chat import FakeBlueClient

MODELS = {
    "devin": ["swe-1", "gpt-x"],
    "claude": ["opus", "sonnet"],
    "opencode": ["oc/m1", "oc/m2"],
}


class ModelsClient(FakeBlueClient):
    """FakeBlueClient + ``GET /models`` with per-agent lists."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.models_calls = []

    def models(self, agent, cwd=None):
        self.models_calls.append(agent)
        if agent not in MODELS:
            raise BlueApiError(
                400, {"code": "unknown_agent", "agent": agent}
            )
        return {
            "models": [{"value": v, "name": v.upper()} for v in MODELS[agent]],
            "default": MODELS[agent][0],
            "live_switch": agent == "devin",
            "source": "static",
        }


def make_secretary(root: Path, store=None, client=None, sec_cfg=None, backend=None):
    store = store or SessionStore(root / "conversations")
    cfg = {
        "agent": {
            "plans_dir": "plans",
            "secretary": {
                "backend": "blue-agent",
                "url": "http://127.0.0.1:1",
                **(sec_cfg or {}),
            },
        }
    }
    with mock.patch.dict("os.environ", {}, clear=True), mock.patch(
        "bluedirector.secretary.core.BlueClient",
        return_value=client if client is not None else ModelsClient(),
    ):
        return Secretary(
            cfg,
            EventBus(),
            Conversation(),
            runner=mock.MagicMock(),
            base_dir=root,
            store=store,
            backend=backend,
        )


class AgentChatOverrideTest(unittest.TestCase):
    def test_clone_keeps_or_overrides(self):
        base = AgentChat(FakeBlueClient(), Path("/tmp"), agent="devin", model="gpt-x")
        same = base.clone()
        self.assertEqual((same.agent, same.model), ("devin", "gpt-x"))
        m = base.clone(model="swe-1")
        self.assertEqual((m.agent, m.model), ("devin", "swe-1"))
        # Another agent drops the model: it belonged to devin.
        c = base.clone(agent="claude")
        self.assertEqual((c.agent, c.model), ("claude", None))
        c2 = base.clone(agent="claude", model="opus")
        self.assertEqual((c2.agent, c2.model), ("claude", "opus"))

    def test_model_forwarded_at_create(self):
        fake = FakeBlueClient()
        chat = AgentChat(fake, Path("/tmp"), agent="claude", model="opus")
        chat.send("hola")
        self.assertEqual(fake.created[0]["agent"], "claude")
        self.assertEqual(fake.created[0]["model"], "opus")

    def test_refused_create_surfaces_detail_verbatim(self):
        from bluedirector.agent_chat import AgentChatError

        class Refusing(FakeBlueClient):
            def create_session(self, **kw):
                raise BlueApiError(
                    400,
                    {"code": "invalid_model", "valid": ["opus", "sonnet"]},
                )

        chat = AgentChat(Refusing(), Path("/tmp"), agent="claude", model="x")
        with self.assertRaises(AgentChatError) as cm:
            chat.send("hola")
        self.assertIn("invalid_model", str(cm.exception))
        self.assertIn("sonnet", str(cm.exception))

    def test_chat_agent_model_latest_wins(self):
        records = [
            {"kind": "meta", "id": "abc", "title": "t"},
            {"kind": "meta", "agent": "claude", "model": "opus"},
            {"kind": "msg", "role": "user", "text": "x"},
            {"kind": "meta", "blue_id": "b1", "agent": "claude", "model": None},
        ]
        self.assertEqual(
            chat_agent_model(records), {"agent": "claude", "model": None}
        )
        self.assertIsNone(chat_agent_model([{"kind": "meta", "blue_id": "b"}]))


class ConversationChoiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = SessionStore(self.root / "conversations")
        self.fake = ModelsClient()
        self.sec = make_secretary(self.root, self.store, self.fake)

    def tearDown(self):
        self.sec.close()

    def test_default_choice_persisted_at_create(self):
        out = self.sec.new_session("plain")
        self.assertEqual((out["agent"], out["model"]), ("devin", None))
        records = list(self.sec._session.lines)
        self.assertEqual(
            chat_agent_model(records), {"agent": "devin", "model": None}
        )
        # No model asked for -> no /models round-trip.
        self.assertEqual(self.fake.models_calls, [])

    def test_explicit_choice_binds_and_persists_with_blue_id(self):
        out = self.sec.new_session("c", agent="claude", model="opus")
        self.assertEqual((out["agent"], out["model"]), ("claude", "opus"))
        info = self.sec.session_info()
        self.assertEqual((info["agent"], info["model"]), ("claude", "opus"))
        self.assertIsNone(info["blue_id"])
        self.assertEqual(info["default_agent"], "devin")
        self.sec.respond("hola")
        created = self.fake.created[-1]
        self.assertEqual((created["agent"], created["model"]), ("claude", "opus"))
        records = list(self.sec._session.lines)
        bound = [r for r in records if r.get("kind") == "meta" and r.get("blue_id")]
        self.assertEqual(
            bound[-1],
            {"kind": "meta", "blue_id": "claude-001", "agent": "claude", "model": "opus"},
        )
        entry = self.store.entry(self.sec.session_info().get("ref"))
        self.assertEqual((entry["agent"], entry["model"]), ("claude", "opus"))
        self.assertEqual(entry["blue_id"], "claude-001")

    def test_config_default_model_applies_to_default_agent_only(self):
        (self.root / "x").mkdir()
        sec = make_secretary(
            self.root / "x", client=self.fake, sec_cfg={"model": "gpt-x"}
        )
        self.addCleanup(sec.close)
        self.assertEqual(sec.new_session()["model"], "gpt-x")
        self.assertEqual(sec.new_session(agent="devin")["model"], "gpt-x")
        # claude never inherits devin's configured model.
        self.assertIsNone(sec.new_session(agent="claude")["model"])

    def test_invalid_model_refused_with_valid_values(self):
        before = self.sec.session_info().get("ref")
        with self.assertRaises(ConversationChoiceError) as cm:
            self.sec.new_session(agent="claude", model="gpt-x")
        d = cm.exception.detail
        self.assertEqual(d["code"], "invalid_model")
        self.assertEqual(d["valid"], ["opus", "sonnet"])
        # Nothing was created or switched.
        self.assertEqual(self.sec.session_info().get("ref"), before)

    def test_unknown_agent_refused(self):
        with self.assertRaises(ConversationChoiceError) as cm:
            self.sec.new_session(agent="gemini")
        self.assertEqual(cm.exception.detail["code"], "unknown_agent")

    def test_unreadable_model_list_defers_to_create(self):
        class NoModels(FakeBlueClient):
            def models(self, agent, cwd=None):
                raise ConnectionError("down")

        self.sec._agent_client = NoModels()
        out = self.sec.new_session(agent="claude", model="whatever")
        self.assertEqual(out["model"], "whatever")

    def test_restart_rebinds_each_conversation(self):
        a = self.sec.new_session("a", agent="claude", model="sonnet")["ref"]
        self.sec.respond("uno")
        b = self.sec.new_session("b", agent="devin", model="gpt-x")["ref"]
        self.sec.respond("dos")
        blue = {
            ref: chat_blue_id(list(self.store.open(ref)[0].lines))
            for ref in (a, b)
        }
        self.sec.close()
        store2 = SessionStore(self.root / "conversations")
        sec2 = make_secretary(self.root, store2, self.fake)
        self.addCleanup(sec2.close)
        for ref, want in ((a, ("claude", "sonnet")), (b, ("devin", "gpt-x"))):
            sec2.resume(ref)
            chat = sec2._agent_chat
            self.assertEqual((chat.agent, chat.model), want)
            self.assertEqual(chat.blue_id, blue[ref])
        # Resuming sends to the bound session — no new create.
        n = len(self.fake.created)
        sec2.respond("tres")
        self.assertEqual(len(self.fake.created), n)
        self.sec = sec2  # tearDown closes it (idempotent close)

    def test_open_conversations_keep_their_own_chat(self):
        a = self.sec.new_session("a", agent="claude", model="opus")["ref"]
        chat_a = self.sec._agent_chat
        self.sec.new_session("b", agent="devin")
        chat_b = self.sec._agent_chat
        self.assertIsNot(chat_a, chat_b)
        self.assertEqual(chat_b.agent, "devin")
        # A turn bound to `a` runs on a's agent while b is current.
        self.sec.respond("en a", conversation=a)
        self.assertEqual(self.fake.created[-1]["agent"], "claude")
        self.assertEqual(self.fake.created[-1]["conversation"], a)

    def test_tool_new_conversation_choice_and_error(self):
        out = self.sec._tool_new_conversation("t", agent="claude", model="sonnet")
        self.assertEqual((out["agent"], out["model"]), ("claude", "sonnet"))
        bad = self.sec._tool_new_conversation("t", agent="claude", model="nope")
        self.assertEqual(bad["code"], "invalid_model")
        self.assertIn("error", bad)

    def test_repick_before_session_then_final(self):
        ref = self.sec.new_session("fresh")["ref"]
        q = self.sec.bus.subscribe()
        out = self.sec.set_conversation_choice(None, agent="claude", model="opus")
        self.assertEqual(out, {"ref": ref, "agent": "claude", "model": "opus"})
        info = self.sec.session_info()
        self.assertEqual((info["agent"], info["model"]), ("claude", "opus"))
        changed = []
        while not q.empty():
            ev = q.get_nowait()
            if ev.type == "conversation_changed":
                changed.append(ev.payload)
        self.assertEqual(changed[-1]["agent"], "claude")
        self.sec.respond("hola")
        self.assertEqual(self.fake.created[-1]["agent"], "claude")
        # Bound now: the choice is final.
        with self.assertRaises(ConversationChoiceError) as cm:
            self.sec.set_conversation_choice(ref, agent="devin")
        self.assertEqual(cm.exception.detail["code"], "session_bound")
        # Survives a reopen from disk.
        self.assertEqual(
            chat_agent_model(list(self.store.open(ref)[0].lines)),
            {"agent": "claude", "model": "opus"},
        )

    def test_repick_background_conversation(self):
        a = self.sec.new_session("a")["ref"]
        self.sec.new_session("b")
        out = self.sec.set_conversation_choice(a, agent="claude")
        self.assertEqual(out["agent"], "claude")
        self.assertNotIn(a, self.sec._contexts)  # released again
        self.sec.resume(a)
        self.assertEqual(self.sec._agent_chat.agent, "claude")

    def test_secretary_models(self):
        out = self.sec.secretary_models("claude")
        self.assertEqual([m["value"] for m in out["models"]], ["opus", "sonnet"])
        self.assertEqual(out["agent"], "claude")
        self.assertEqual(
            out["agents"], ["devin", "claude", "echo", "opencode"]
        )
        self.assertEqual(out["default_agent"], "devin")
        self.assertEqual(self.sec.secretary_models()["agent"], "devin")


class TestingBackendTest(unittest.TestCase):
    def test_echo_agent_binds_without_a_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = make_secretary(Path(tmp))
            try:
                out = sec.new_session(agent="echo")
                self.assertEqual(out["agent"], "echo")
                self.assertEqual(sec.session_info()["agent"], "echo")
            finally:
                sec.close()

    def test_unknown_backend_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                make_secretary(Path(tmp), backend="gemini")

    def test_records_era_store_conflict_names_the_fix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SessionStore(root / "conversations")
            self.assertIsNone(store.check_mode("records"))  # old install
            sec = make_secretary(root, store)
            try:
                self.assertIsNotNone(sec.mode_conflict)
                msg = str(ModeConflictError(sec.mode_conflict))
                self.assertIn("Gemini backend was removed", msg)
                self.assertIn("mv ", msg)
            finally:
                sec.close()


class RestSurfaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.fake = ModelsClient()
        self.sec = make_secretary(root, client=self.fake)
        self.addCleanup(self.sec.close)
        api.state.secretary = self.sec
        self.http = TestClient(api)

    def test_new_conversation_with_choice(self):
        r = self.http.post(
            "/conversations/new",
            json={"title": "x", "agent": "claude", "model": "opus"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["agent"], "claude")
        self.assertEqual(r.json()["model"], "opus")

    def test_new_conversation_invalid_model_400(self):
        r = self.http.post(
            "/conversations/new", json={"agent": "claude", "model": "gpt-x"}
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["detail"]["code"], "invalid_model")
        self.assertEqual(r.json()["detail"]["valid"], ["opus", "sonnet"])

    def test_secretary_models_endpoint(self):
        r = self.http.get("/secretary/models", params={"agent": "claude"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["default"], "opus")
        r = self.http.get("/secretary/models", params={"agent": "nope"})
        self.assertEqual(r.status_code, 400)

    def test_secretary_models_sidecar_error_passthrough(self):
        class Broken(ModelsClient):
            def models(self, agent, cwd=None):
                raise BlueApiError(503, {"code": "agent_not_ready"})

        self.sec._agent_client = Broken()
        r = self.http.get("/secretary/models")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["detail"]["code"], "agent_not_ready")


if __name__ == "__main__":
    unittest.main()
