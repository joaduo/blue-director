"""agent_backend tool + backend readiness plumbing: runner default
set/get, agent_unavailable errors, GET /backends passthrough, and the
bsec sudoers fragment's claude pins."""
import sys
import tempfile
import types
import unittest
import unittest.mock as mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from blue_fakes import make_runner  # noqa: E402
from bluedirector.dispatcher import AgentUnavailableError  # noqa: E402
from bluedirector.secretary import Secretary  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bsec"))
import users as bsec_users  # noqa: E402


def _secretary(runner):
    """Bare-bones Secretary for calling _tool_* methods directly —
    the tools only touch self.runner."""
    sec = types.SimpleNamespace(runner=runner)
    sec._tool_agent_backend = Secretary._tool_agent_backend.__get__(sec)
    return sec


class AgentBackendToolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runner, self.client = make_runner(self.root)
        self.addCleanup(self.runner.close)

    def test_tool_list_reports_backends(self):
        self.client.backends_result = {
            "supported": ["devin", "claude", "echo", "opencode"],
            "agent_users_mode": True,
            "backends": {"claude": {"users": {"work": {"spawn": "ok"}}}},
        }
        out = _secretary(self.runner)._tool_agent_backend("list")
        self.assertEqual(
            out["supported"], ["devin", "claude", "echo", "opencode"]
        )
        self.assertEqual(out["default"], self.runner.default_agent)
        self.assertTrue(out["backends"]["agent_users_mode"])
        self.assertEqual(self.client.order[-1], "backends")

    def test_tool_list_surfaces_sidecar_error(self):
        self.client.backends_fail = RuntimeError("sidecar down")
        out = _secretary(self.runner)._tool_agent_backend("list")
        self.assertIn("backends_error", out)
        self.assertIn("sidecar down", str(out["backends_error"]))

    def test_tool_set_changes_default(self):
        self.runner.agents = ["devin", "claude"]
        out = _secretary(self.runner)._tool_agent_backend(
            "set", backend="claude"
        )
        self.assertEqual(out["default"], "claude")
        self.assertFalse(out["persisted"])
        self.assertEqual(self.runner.default_agent, "claude")

    def test_tool_set_rejects_unavailable(self):
        self.runner.agents = ["devin"]
        out = _secretary(self.runner)._tool_agent_backend(
            "set", backend="claude"
        )
        self.assertEqual(out["error"], "agent_unavailable")
        self.assertEqual(out["agent"], "claude")
        self.assertEqual(out["enabled"], ["devin"])
        self.assertEqual(self.runner.default_agent, "devin")

    def test_tool_set_requires_backend(self):
        out = _secretary(self.runner)._tool_agent_backend("set")
        self.assertEqual(out["error"], "backend is required for set")

    def test_tool_unknown_action(self):
        out = _secretary(self.runner)._tool_agent_backend("bogus")
        self.assertIn("unknown action", out["error"])

    def test_set_default_agent_raises(self):
        with self.assertRaises(AgentUnavailableError) as cm:
            self.runner.set_default_agent("claude")
        self.assertEqual(cm.exception.agent, "claude")
        self.assertEqual(cm.exception.allowed, ["devin"])

    def test_explicit_agent_still_overrides(self):
        """dispatch_plan(agent=...) passes through as the per-dispatch
        override regardless of the runtime default."""
        plan = self.root / "p.md"
        plan.write_text("# plan")
        self.runner.agents = ["devin", "claude"]
        self.runner.set_default_agent("devin")
        d = self.runner.start(plan, project="proj", agent="claude")
        self.assertEqual(d.agent, "claude")
        self.assertEqual(self.client.created[-1]["agent"], "claude")

    def test_default_applies_when_no_override(self):
        plan = self.root / "p.md"
        plan.write_text("# plan")
        self.runner.agents = ["devin", "claude"]
        self.runner.set_default_agent("claude")
        d = self.runner.start(plan, project="proj")
        self.assertEqual(d.agent, "claude")
        self.assertEqual(self.client.created[-1]["agent"], "claude")


class SudoersFragmentTest(unittest.TestCase):
    def test_pins_claude_rules(self):
        with mock.patch.object(
            bsec_users, "user_home", return_value="/Users/myuser"
        ):
            frag = bsec_users.sudoers_fragment(
                "work", "/path/devin", claude="/path/claude"
            )
        # The claude spawn rule is pinned to the libexec wrapper and
        # the resolved binary; arbitrary args allowed (SDK stream-json
        # + `-v`).
        self.assertIn(
            f"{bsec_users.CLAUDE_WRAPPER_PATH} /path/claude *", frag
        )
        # Auth probe pinned, no args.
        self.assertIn(bsec_users.CLAUDE_AUTH_PROBE_PATH, frag)
        # Auth/SDK env forwarded to the agent user — env_keep is
        # generated from the session allowlist (prefix globs).
        self.assertIn("ANTHROPIC_*", frag)
        self.assertIn("CLAUDE_*", frag)

    def test_without_claude_omits_claude_rules(self):
        with mock.patch.object(
            bsec_users, "user_home", return_value="/Users/myuser"
        ):
            frag = bsec_users.sudoers_fragment("work", "/path/devin")
        # No claude wrapper/auth-probe rules — but env_keep is still
        # emitted (the allowlist applies to devin spawns too).
        self.assertNotIn(bsec_users.CLAUDE_WRAPPER_PATH, frag)
        self.assertNotIn(bsec_users.CLAUDE_AUTH_PROBE_PATH, frag)


if __name__ == "__main__":
    unittest.main()
