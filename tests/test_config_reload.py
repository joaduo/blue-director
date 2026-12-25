"""Hot-reload tests: ConfigWatcher, Secretary.apply_config and
BlueRunner.apply_config — echo / blue-agent backends over fake sidecars.

Run: uv run python -m unittest discover -s tests -v
"""

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

from bluedirector.config import ConfigWatcher
from bluedirector.conversation import Conversation
from bluedirector.events import EventBus
from bluedirector.secretary import Secretary
from bluedirector.sessions import SessionStore
from tests.blue_fakes import make_runner


def make_secretary(root: Path, cfg: dict, backend="blue-agent") -> Secretary:
    store = SessionStore(root / "conversations")
    runner, _ = make_runner(root)
    with mock.patch.dict("os.environ", {}, clear=True):
        sec = Secretary(
            cfg,
            EventBus(),
            Conversation(),
            runner,
            root,
            store,
            backend=backend,
        )
    sec._test_runner = runner  # keep the runner alive with the secretary
    return sec


class SecretaryApplyConfigTest(unittest.TestCase):
    """``agent.secretary.agent``/``model`` hot-reload: the defaults new
    conversations get; bound conversations keep theirs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = {
            "agent": {
                "plans_dir": "plans",
                "sessions": {"resume_latest": False},
                "secretary": {"url": "http://127.0.0.1:1"},
            }
        }
        self.sec = make_secretary(self.root, self.cfg, backend="blue-agent")
        self.addCleanup(self.sec.close)
        self.addCleanup(self.sec._test_runner.close)

    def _with_secretary(self, **sec_cfg):
        agent = {
            **self.cfg["agent"],
            "secretary": {**self.cfg["agent"]["secretary"], **sec_cfg},
        }
        return {**self.cfg, "agent": agent}

    def test_unchanged_config_is_noop(self):
        self.assertEqual(self.sec.apply_config(self.cfg), {"changed": []})

    def test_defaults_change_for_new_conversations_only(self):
        bound = self.sec._agent_chat
        out = self.sec.apply_config(
            self._with_secretary(agent="claude", model="opus")
        )
        self.assertEqual(
            sorted(out["changed"]),
            ["agent.secretary.agent", "agent.secretary.model"],
        )
        # The open conversation keeps the agent it was opened with.
        self.assertEqual((bound.agent, bound.model), ("devin", None))
        self.sec.new_session()
        chat = self.sec._agent_chat
        self.assertEqual((chat.agent, chat.model), ("claude", "opus"))
        info = self.sec.session_info()
        self.assertEqual(info["default_agent"], "claude")
        self.assertEqual(info["default_model"], "opus")

    def test_identical_config_has_nothing_to_apply(self):
        (self.root / "same").mkdir()
        sec = make_secretary(self.root / "same", self.cfg)
        self.addCleanup(sec.close)
        self.addCleanup(sec._test_runner.close)
        out = sec.apply_config(dict(self.cfg))
        self.assertEqual(out, {"changed": []})


class RunnerApplyConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runner, self.client = make_runner(
            self.root,
            config_payload={
                "agent_users": {},
                "agent_user_setup_scripts": {},
                "devin_path": None,
                "claude_path": None,
                "opencode_path": None,
                "loop_guard_enabled": None,
                "loop_guard_max_noops": None,
                "loop_guard_window_s": None,
                "acp_idle_timeout_s": None,
                "process_sweep_enabled": None,
                "process_sweep_settle_s": None,
                "process_sweep_user_delay_s": None,
                "process_sweep_ignore": None,
            },
        )
        self.addCleanup(self.runner.close)

    def test_scalars_apply(self):
        out = self.runner.apply_config(
            {
                "agents": ["devin", "claude"],
                "default_agent": "claude",
                "max_sessions": 2,
                "poll_s": 9.0,
                "worktree_auto": True,
                "permission": {"mode": "prompt"},
                "model": "m-x",
            }
        )
        self.assertEqual(self.runner.agents, ["devin", "claude"])
        self.assertEqual(self.runner.default_agent, "claude")
        self.assertEqual(self.runner.max_sessions, 2)
        self.assertEqual(self.runner.poll_s, 9.0)
        self.assertTrue(self.runner.worktree_auto)
        self.assertEqual(self.runner.permission, {"mode": "prompt"})
        self.assertEqual(self.runner.model, "m-x")
        self.assertEqual(self.client.pushed_configs, [])

    def test_payload_change_pushes_immediately(self):
        out = self.runner.apply_config(
            {"agent_users": {"work": {"path": "~/projects"}}}
        )
        self.assertIn("runner.config_payload", out["changed"])
        self.assertEqual(
            self.client.pushed_configs[-1]["agent_users"],
            {"work": {"path": "~/projects"}},
        )

    def test_unchanged_is_noop(self):
        # Matches the make_runner defaults (poll_s=0.05, max_sessions=4,
        # default payload) — a faithful re-apply changes nothing.
        out = self.runner.apply_config(
            {"poll_s": 0.05, "max_sessions": 4}
        )
        self.assertEqual(out, {"changed": []})
        self.assertEqual(self.client.pushed_configs, [])

    def test_push_failure_does_not_raise(self):
        self.client.config_push_error = RuntimeError("sidecar down")
        out = self.runner.apply_config(
            {"agent_users": {"work": {"path": "~/projects"}}}
        )
        self.assertIn("runner.config_payload", out["changed"])

    def test_projects_swap(self):
        new_projects = object()
        out = self.runner.apply_config({}, new_projects)
        self.assertIn("runner.projects", out["changed"])
        self.assertIs(self.runner.projects, new_projects)


class ConfigWatcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg_path = self.root / "agent_config.yaml"
        self.cfg_path.write_text("agent:\n  port: 1\n")

    def _loader(self):
        return yaml.safe_load(self.cfg_path.read_text()) or {}

    def _make(self, got, bus=None):
        w = ConfigWatcher(
            on_change=lambda cfg: got.append(cfg) or {"changed": ["x"]},
            bus=bus,
            poll_s=0.02,
            paths=[self.cfg_path],
            loader=self._loader,
        )
        self.addCleanup(w.close)
        return w

    def test_change_fires_callback_once(self):
        got = []
        self._make(got).start({})
        self.cfg_path.write_text("agent:\n  port: 2\n")
        deadline = time.time() + 5
        while not got and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["agent"]["port"], 2)
        time.sleep(0.1)
        self.assertEqual(len(got), 1)

    def test_yaml_error_keeps_last_good(self):
        got = []
        bus = EventBus()
        events = bus.subscribe()
        self._make(got, bus=bus).start({})
        self.cfg_path.write_text("agent: [broken\n")
        deadline = time.time() + 5
        ev = None
        while time.time() < deadline:
            try:
                ev = events.get(timeout=0.05)
                break
            except Exception:
                pass
        self.assertEqual(got, [])
        self.assertIsNotNone(ev)
        self.assertEqual(ev.type, "config_error")

    def test_poll_zero_starts_no_thread(self):
        w = ConfigWatcher(
            on_change=lambda cfg: {},
            poll_s=0,
            paths=[self.cfg_path],
            loader=self._loader,
        )
        w.start({})
        self.assertIsNone(w._thread)
        w.close()


if __name__ == "__main__":
    unittest.main()
