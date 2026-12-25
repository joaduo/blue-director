"""bsec secretary-user machinery — config resolution (--config >
$BSEC_AGENT_CONFIG > ~/.config/blue-director/[<env>.]agent_config.yaml),
--is-secretary fail-closed checks, secretary_spec resolution, and the
`bsec config --for secagent` export."""

import contextlib
import io
import json
import subprocess
import unittest
from unittest import mock
from pathlib import Path

from bsec import users


def _cfg(secretary_user=None):
    agent = {"runner": {"agent_users": {"work": {"path": "~/projects"}}}}
    if secretary_user is not None:
        agent["secretary"] = {"user": secretary_user}
    return {"agent": agent}


SEC_USER = {
    "name": "secretary-beta",
    "path": "~/projects/beta",
    "repo": "/src/secretary-home",
    "branch": "beta",
}


class ConfigResolutionTest(unittest.TestCase):
    def test_bsec_agent_config_wins(self):
        """$BSEC_AGENT_CONFIG beats the XDG default."""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            env_yaml = Path(td) / "env.yaml"
            env_yaml.write_text("agent: {}\n")
            with mock.patch.dict(
                "os.environ",
                {"BSEC_AGENT_CONFIG": str(env_yaml), "HOME": td},
                clear=True,
            ):
                p = users._resolve_config_path(None)
            self.assertEqual(str(p), str(env_yaml))

    def test_flag_beats_env(self):
        with mock.patch.dict(
            "os.environ", {"BSEC_AGENT_CONFIG": "/tmp/env.yaml"}
        ):
            p = users._resolve_config_path("/flagged.yaml")
        self.assertEqual(str(p), "/flagged.yaml")

    def test_xdg_default(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict("os.environ", {"HOME": td}, clear=True):
                p = users._resolve_config_path(None)
            self.assertEqual(
                p,
                Path(td) / ".config" / "blue-director"
                / "agent_config.yaml",
            )

    def test_env_var_prefix(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "BLUEDIRECTOR_ENV": "dev"}
            with mock.patch.dict("os.environ", env, clear=True):
                p = users._resolve_config_path(None)
            self.assertEqual(p.name, "dev.agent_config.yaml")

    def test_env_flag_beats_env_var(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "BLUEDIRECTOR_ENV": "dev"}
            with mock.patch.dict("os.environ", env, clear=True):
                p = users._resolve_config_path(None, env="beta")
            self.assertEqual(p.name, "beta.agent_config.yaml")


class InitTest(unittest.TestCase):
    def test_init_seeds_both_files(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict("os.environ", {"HOME": td}, clear=True):
                users.cmd_init()
                d = Path(td) / ".config" / "blue-director"
                agent = d / "agent_config.yaml"
                base = d / "config.yaml"
                self.assertTrue(agent.is_file())
                self.assertTrue(base.is_file())
                self.assertIn("agent", agent.read_text())
                self.assertIn("device", base.read_text())

    def test_init_env_prefix(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict("os.environ", {"HOME": td}, clear=True):
                users.cmd_init(env="dev")
                d = Path(td) / ".config" / "blue-director"
                self.assertTrue((d / "dev.agent_config.yaml").is_file())
                self.assertTrue((d / "dev.config.yaml").is_file())
                self.assertFalse((d / "agent_config.yaml").exists())

    def test_init_never_overwrites(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / ".config" / "blue-director"
            d.mkdir(parents=True)
            (d / "agent_config.yaml").write_text("keep: me\n")
            with mock.patch.dict("os.environ", {"HOME": td}, clear=True):
                users.cmd_init()
            self.assertEqual(
                (d / "agent_config.yaml").read_text(), "keep: me\n"
            )


class SecretarySpecTest(unittest.TestCase):
    def test_spec_splits_path(self):
        spec = users.secretary_spec(_cfg(SEC_USER), resolve_home=False)
        self.assertEqual(spec["name"], "secretary-beta")
        self.assertEqual(spec["projects_root"], "~/projects")
        self.assertEqual(spec["project_name"], "beta")
        home_root = "/Users" if users.IS_MACOS else "/home"
        self.assertEqual(
            spec["project_path"],
            f"{home_root}/secretary-beta/projects/beta",
        )
        self.assertEqual(spec["repo"], "/src/secretary-home")
        self.assertEqual(spec["branch"], "beta")

    def test_missing_block_raises(self):
        with self.assertRaises(users.BsecError):
            users.secretary_spec(_cfg(None))

    def test_user_type(self):
        cfg = _cfg(SEC_USER)
        self.assertEqual(users.user_type_for("secretary-beta", cfg), "secretary")
        self.assertEqual(users.user_type_for("work", cfg), "agent")


class SecretaryFlagTest(unittest.TestCase):
    def test_declared_name_requires_flag(self):
        with self.assertRaisesRegex(users.BsecError, "--is-secretary"):
            users._check_secretary_flag(
                "secretary-beta", _cfg(SEC_USER), is_secretary=False
            )

    def test_flag_requires_declared_name(self):
        with self.assertRaisesRegex(users.BsecError, "not the declared"):
            users._check_secretary_flag(
                "work", _cfg(SEC_USER), is_secretary=True
            )

    def test_flag_with_matching_name_ok(self):
        users._check_secretary_flag(
            "secretary-beta", _cfg(SEC_USER), is_secretary=True
        )

    def test_regular_name_no_flag_ok(self):
        users._check_secretary_flag("work", _cfg(SEC_USER), is_secretary=False)


class SecagentConfigTest(unittest.TestCase):
    def _git_repo(self, path: Path, branch="beta"):
        def git(*args):
            subprocess.run(
                ["git", "-C", str(path), *args],
                check=True, capture_output=True,
            )
        path.mkdir(parents=True, exist_ok=True)
        git("init", "-b", branch)
        (path / "f.txt").write_text("x")
        git("add", "f.txt")
        git("-c", "user.email=t@t", "-c", "user.name=t",
            "commit", "-m", "init")

    def test_export_shape(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "origin"
            self._git_repo(repo, "beta")
            sec = dict(SEC_USER, repo=str(repo))
            with mock.patch.object(users, "user_exists", lambda n: True):
                out = users.secagent_config(_cfg(sec))
        users_entry = out["agent_users"]["secretary-beta"]
        self.assertEqual(users_entry["path"], "~/projects")
        proj = users_entry["projects"]["beta"]
        self.assertEqual(proj["kind"], "secretary-home")
        self.assertEqual(proj["branch"], "beta")
        self.assertEqual(proj["repo"], str(repo))
        scripts = out["agent_user_setup_scripts"]
        self.assertEqual(
            scripts["setup_project"], "scripts/setup_secretary_project.sh"
        )
        self.assertIsNone(scripts["setup_plan"])
        self.assertIsNone(scripts["teardown_plan"])

    def test_missing_user_errors(self):
        with mock.patch.object(users, "user_exists", lambda n: False):
            with self.assertRaisesRegex(users.BsecError, "bsec user add"):
                users.secagent_config(_cfg(SEC_USER))

    def test_missing_branch_errors(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "origin"
            self._git_repo(repo, "other")
            sec = dict(SEC_USER, repo=str(repo))  # branch beta absent
            with mock.patch.object(users, "user_exists", lambda n: True):
                with self.assertRaisesRegex(users.BsecError, "branch"):
                    users.secagent_config(_cfg(sec))


class UserAddFailClosedTest(unittest.TestCase):
    def test_add_secretary_name_without_flag_refuses(self):
        """`bsec user add <secretary-name>` must refuse before any
        privileged call when the name is config-declared."""
        calls = []
        with mock.patch.object(
            users, "_load_agent_config", lambda p, env=None: _cfg(SEC_USER)
        ), mock.patch.object(
            users, "sh", side_effect=lambda *a, **k: calls.append(a)
        ):
            with self.assertRaisesRegex(users.BsecError, "--is-secretary"):
                users.cmd_user_add("secretary-beta", None, None)
        self.assertEqual(calls, [])

    def test_add_requires_resolvable_config(self):
        with mock.patch.object(
            users, "_load_agent_config", lambda p, env=None: None
        ):
            with self.assertRaisesRegex(users.BsecError, "resolve"):
                users.cmd_user_add("work", None, None)


class ConfigExportTest(unittest.TestCase):
    def test_export_for_runner_unchanged(self):
        with mock.patch.object(
            users, "_load_agent_config", lambda p, env=None: _cfg(None)
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                users.cmd_config_export(None, None, "runner")
        data = json.loads(out.getvalue())
        self.assertIn("work", data["agent_users"])

    def test_export_for_secagent(self):
        spec = {
            "name": "secretary-beta",
            "path": "~/projects/beta",
            "repo": "",
            "branch": "",
        }
        with mock.patch.object(
            users, "_load_agent_config", lambda p, env=None: _cfg(spec)
        ), mock.patch.object(users, "user_exists", lambda n: True):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                users.cmd_config_export(None, None, "secagent")
        data = json.loads(out.getvalue())
        self.assertIn("secretary-beta", data["agent_users"])
        proj = data["agent_users"]["secretary-beta"]["projects"]["beta"]
        self.assertEqual(proj["kind"], "secretary-home")
        self.assertNotIn("branch", proj)


if __name__ == "__main__":
    unittest.main()
