"""Agent model selection + visibility on the secretary side:
dispatch_plan / plan_queue `model` param, invalid-model errors listing
valid values, `model` in agent_sessions / task status, the
agent_backend models action, the agent_model tool and the REST
surface (/dispatch, /plan-queues, /agents/models,
/agents/sessions/{ref}/model).

Run: uv run python -m unittest tests.test_agent_models -v
"""

import os

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from bluedirector.conversation import Conversation
from bluedirector.events import EventBus
from bluedirector.server import api
from bluedirector.sessions import SessionStore
from tests.blue_fakes import make_echo_secretary, make_runner


class AgentModelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = SessionStore(self.tmp / "conversations")
        self.bus = EventBus()
        self.runner, self.client = make_runner(self.tmp, config_payload={})
        self.addCleanup(self.runner.close)
        self.runner.agents = ["devin", "claude"]
        # The secretary shares the runner's fake client — dispatch and
        # /agents/models assertions both land on it.
        self.sec, _ = make_echo_secretary(
            {"agent": {"plans_dir": "plans"}},
            self.bus,
            Conversation(),
            self.runner,
            self.tmp,
            self.store,
            client=self.client,
        )
        (self.tmp / "one.md").write_text("plan one")
        (self.tmp / "two.md").write_text("plan two")
        api.state.secretary = self.sec
        api.state.runner = self.runner
        self.http = TestClient(api)

    # -- dispatch -------------------------------------------------------

    def test_dispatch_without_model_keeps_backend_default(self):
        out = self.sec._tool_dispatch_plan("one.md", project="proj")
        self.assertNotIn("error", out)
        # Nothing explicit is sent — the backend default applies.
        self.assertIsNone(self.client.created[-1]["model"])
        # ...and the resolved default is what the session reports.
        self.assertEqual(out["model"], "swe-1")

    def test_dispatch_with_valid_model_records_it(self):
        out = self.sec._tool_dispatch_plan(
            "one.md", project="proj", model="gpt-x"
        )
        self.assertEqual(self.client.created[-1]["model"], "gpt-x")
        self.assertEqual(out["model"], "gpt-x")
        status = self.sec._tool_task_status(out["dispatch_id"])
        self.assertIn("gpt-x", str(status))

    def test_dispatch_invalid_model_lists_valid_values(self):
        out = self.sec._tool_dispatch_plan(
            "one.md", project="proj", agent="claude", model="gpt-x"
        )
        self.assertEqual(out["error"], "invalid_model")
        self.assertEqual(out["agent"], "claude")
        self.assertEqual(out["valid"], ["opus", "sonnet"])
        self.assertEqual(self.client.created, [])

    def test_runner_config_model_still_applies_without_override(self):
        self.runner.model = "gpt-x"
        self.sec._tool_dispatch_plan("one.md", project="proj")
        self.assertEqual(self.client.created[-1]["model"], "gpt-x")
        for s in self.client.sessions.values():
            s["state"] = "idle"
        self.sec._tool_dispatch_plan(
            "two.md", project="proj", model="swe-1"
        )
        self.assertEqual(self.client.created[-1]["model"], "swe-1")

    # -- plan queue -----------------------------------------------------

    def test_enqueue_with_model_dispatches_it(self):
        res = self.sec._tool_plan_queue(
            "enqueue", plan_path="one.md", project="proj", model="gpt-x"
        )
        self.assertTrue(res["dispatched"], res)
        self.assertEqual(res["entry"]["model"], "gpt-x")
        self.assertEqual(self.client.created[-1]["model"], "gpt-x")

    def test_enqueue_invalid_model_fails_before_queueing(self):
        res = self.sec._tool_plan_queue(
            "enqueue", plan_path="one.md", project="proj", model="nope"
        )
        self.assertEqual(res["error"], "invalid_model")
        self.assertEqual(res["valid"], ["swe-1", "gpt-x"])
        self.assertEqual(self.sec.plan_queue.lanes(), [])
        self.assertEqual(self.client.created, [])

    def test_enqueue_without_model_has_no_model_field(self):
        res = self.sec._tool_plan_queue(
            "enqueue", plan_path="one.md", project="proj"
        )
        self.assertNotIn("model", res["entry"])
        self.assertIsNone(self.client.created[-1]["model"])

    # -- visibility -----------------------------------------------------

    def test_agent_sessions_include_model(self):
        self.sec._tool_dispatch_plan("one.md", project="proj", model="gpt-x")
        for s in self.client.sessions.values():
            s["state"] = "idle"  # free the checkout for the next one
        self.sec._tool_dispatch_plan("two.md", project="proj")
        rows = self.sec._tool_agent_sessions()["sessions"]
        self.assertEqual(
            sorted(r["model"] for r in rows), ["gpt-x", "swe-1"]
        )

    def test_models_action_and_model_change(self):
        out = self.sec._tool_agent_backend("models")
        self.assertEqual(set(out["models"]), {"devin", "claude"})
        self.assertTrue(out["models"]["devin"]["live_switch"])
        only = self.sec._tool_agent_backend("models", backend="claude")
        self.assertEqual(list(only["models"]), ["claude"])

        d = self.sec._tool_dispatch_plan("one.md", project="proj")
        res = self.sec._tool_agent_model(d["blue_id"], "gpt-x")
        self.assertEqual(res["applied"], "live")
        self.assertEqual(self.runner.registry.get(d["blue_id"]).model, "gpt-x")
        bad = self.sec._tool_agent_model(d["blue_id"], "nope")
        self.assertEqual(bad["error"], "invalid_model")

    def test_models_sidecar_failure_reported_per_backend(self):
        self.client.models_fail = RuntimeError("devin acp down")
        out = self.runner.models("devin")
        self.assertEqual(out["devin"]["models"], [])
        self.assertIn("devin acp down", out["devin"]["error"])
        # No list -> no secretary-side verdict on enqueue.
        self.runner.check_model("devin", "whatever")

    # -- REST -----------------------------------------------------------

    def test_rest_surface(self):
        r = self.http.get("/agents/models")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.json()["models"]["devin"]["default"], "swe-1"
        )
        r = self.http.post(
            "/dispatch",
            json={"plan_path": "one.md", "project": "proj",
                  "model": "nope"},
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["detail"]["valid"], ["swe-1", "gpt-x"])
        r = self.http.post(
            "/dispatch",
            json={"plan_path": "one.md", "project": "proj",
                  "model": "gpt-x"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        blue_id = r.json()["blue_id"]
        r = self.http.get("/agents/sessions")
        (row,) = r.json()["sessions"]
        self.assertEqual(row["model"], "gpt-x")

        r = self.http.post(
            f"/agents/sessions/{blue_id}/model", json={"model": "swe-1"}
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["model"], "swe-1")
        r = self.http.get(f"/agents/sessions/{blue_id}")
        self.assertEqual(r.json()["model"], "swe-1")

        # Claude mid-turn -> 409 session_busy.
        self.client.sessions[blue_id]["state"] = "idle"
        r = self.http.post(
            "/dispatch",
            json={"plan_path": "two.md", "project": "proj",
                  "agent": "claude"},
        )
        cblue = r.json()["blue_id"]
        r = self.http.post(
            f"/agents/sessions/{cblue}/model", json={"model": "opus"}
        )
        self.assertEqual(r.status_code, 409)

        r = self.http.post(
            "/plan-queues",
            json={"plan_path": "one.md", "project": "proj",
                  "checkout": "main", "model": "nope"},
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["detail"]["error"], "invalid_model")


if __name__ == "__main__":
    unittest.main()
