"""bsec.users node toolchain — brew detection, env probe pinning,
shared pnpm store, doctor reporting.

Privileged calls are mocked: `users.sh` stands in for brew/sudo, so
no real installs or OS users are needed.
"""

import contextlib
import io
import os
import pwd
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bsec import users


def _cp(cmd, stdout="", stderr="", rc=0):
    return subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr=stderr)


class NodeStackTest(unittest.TestCase):
    def test_sudoers_fragment_pins_env_probe(self):
        with mock.patch.object(users, "user_home", return_value="/Users/myuser"):
            frag = users.sudoers_fragment("work", "/path/devin")
        self.assertIn(f"{users.ENV_PROBE_PATH}\n", frag)

    def test_env_probe_shipped_in_libexec(self):
        self.assertIn("agent-env-check", users.LIBEXEC_FILES)

    def test_wrappers_and_probe_share_brew_path(self):
        for tmpl in (
            users.WRAPPER_TEMPLATE,
            users.CLAUDE_WRAPPER_TEMPLATE,
            users.ENV_PROBE_TEMPLATE,
        ):
            self.assertIn("/opt/homebrew/bin", tmpl)
            self.assertIn('case ":$PATH:"', tmpl)

    def test_probe_template_has_shared_store(self):
        self.assertIn(users.PNPM_STORE_DIR, users.ENV_PROBE_TEMPLATE)
        self.assertNotIn("@PNPM_STORE_DIR@", users.ENV_PROBE_TEMPLATE)

    def _prefix(self, installed=()):
        """Fake brew prefix: bin/brew, Cellar/<formula>/<ver>, locks."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "bin").mkdir()
        (root / "bin" / "brew").write_text("#!/bin/sh\nexit 99\n")
        (root / "Cellar").mkdir()
        (root / "var" / "homebrew" / "locks").mkdir(parents=True)
        for formula in installed:
            (root / "Cellar" / formula / "1.0.0").mkdir(parents=True)
        return root

    def _run_ensure(self, brew):
        calls = []

        def fake(cmd, **kw):
            calls.append(list(cmd))
            return _cp(cmd)

        out = io.StringIO()
        with (
            mock.patch.object(users, "IS_MACOS", True),
            mock.patch.object(users, "BREW_PREFIXES", ()),
            mock.patch.object(users, "brew_bin", return_value=brew),
            mock.patch.object(users, "sh", side_effect=fake),
            contextlib.redirect_stdout(out),
        ):
            users.ensure_node_stack()
        return calls, out.getvalue()

    def test_ensure_node_stack_installs_only_missing(self):
        root = self._prefix(installed=("node",))
        brew = str(root / "bin" / "brew")
        calls, _ = self._run_ensure(brew)
        self.assertNotIn([brew, "install", "node"], calls)
        self.assertIn([brew, "install", "pnpm"], calls)

    def test_ensure_node_stack_idempotent_when_installed(self):
        root = self._prefix(installed=users.NODE_FORMULAE)
        calls, _ = self._run_ensure(str(root / "bin" / "brew"))
        self.assertEqual(calls, [])

    @unittest.skipIf(os.geteuid() == 0, "root bypasses permission bits")
    def test_ensure_node_stack_non_writable_prefix_warns_owner(self):
        root = self._prefix(installed=("node",))
        locks = root / "var" / "homebrew" / "locks"
        for d in (root / "Cellar", locks):
            d.chmod(0o555)
            self.addCleanup(d.chmod, 0o755)
        calls, out = self._run_ensure(str(root / "bin" / "brew"))
        self.assertEqual(calls, [])  # never attempts brew install
        owner = pwd.getpwuid(os.getuid()).pw_name
        self.assertIn("pnpm missing", out)
        self.assertIn(f"as {owner}, the brew prefix owner", out)
        self.assertNotIn("node missing", out)

    def test_ensure_node_stack_skips_non_macos(self):
        with (
            mock.patch.object(users, "IS_MACOS", False),
            mock.patch.object(users, "sh") as sh,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            users.ensure_node_stack()
        sh.assert_not_called()

    def test_ensure_node_stack_warns_without_brew(self):
        out = io.StringIO()
        with (
            mock.patch.object(users, "IS_MACOS", True),
            mock.patch.object(users, "brew_bin", return_value=None),
            contextlib.redirect_stdout(out),
        ):
            users.ensure_node_stack()
        self.assertIn("brew not found", out.getvalue())


class BrewCellarProbeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "bin").mkdir()
        (self.root / "bin" / "brew").write_text("")
        (self.root / "Cellar").mkdir()
        self.brew = str(self.root / "bin" / "brew")
        patcher = mock.patch.object(users, "BREW_PREFIXES", ())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_installed(self):
        (self.root / "Cellar" / "node" / "24.1.0").mkdir(parents=True)
        with mock.patch.object(users, "sh") as sh:
            self.assertTrue(users.brew_formula_installed(self.brew, "node"))
        sh.assert_not_called()  # never shells out to brew

    def test_not_installed(self):
        self.assertFalse(users.brew_formula_installed(self.brew, "node"))
        # empty keg dir (interrupted uninstall) is not an install
        (self.root / "Cellar" / "node").mkdir()
        self.assertFalse(users.brew_formula_installed(self.brew, "node"))

    def test_keg_only_versioned_formula(self):
        (self.root / "Cellar" / "node@22" / "22.11.0_1").mkdir(parents=True)
        self.assertTrue(users.brew_formula_installed(self.brew, "node@22"))
        self.assertFalse(users.brew_formula_installed(self.brew, "node"))

    def test_prefix_from_brew_path_and_fallback(self):
        self.assertEqual(users.brew_prefix(self.brew), self.root)
        with mock.patch.object(users, "BREW_PREFIXES", (str(self.root),)):
            self.assertEqual(users.brew_prefix(None), self.root)
        self.assertIsNone(users.brew_prefix(None))

    def test_doctor_reports_installed_without_brew_call(self):
        for f in users.NODE_FORMULAE:
            (self.root / "Cellar" / f / "1.0").mkdir(parents=True)
        out = io.StringIO()
        with (
            mock.patch.object(users, "IS_MACOS", True),
            mock.patch.object(users, "brew_bin", return_value=self.brew),
            mock.patch.object(users, "ENV_PROBE_PATH", "/nonexistent"),
            mock.patch.object(users, "PNPM_STORE_DIR", "/nonexistent"),
            contextlib.redirect_stdout(out),
        ):
            users.doctor_node_stack("work")
        for f in users.NODE_FORMULAE:
            self.assertIn(f"brew: {f} installed", out.getvalue())


class DoctorNodeStackTest(unittest.TestCase):
    def test_probe_missing_and_store_missing(self):
        out = io.StringIO()
        with (
            mock.patch.object(users, "IS_MACOS", False),
            mock.patch.object(users, "ENV_PROBE_PATH", "/nonexistent/probe"),
            mock.patch.object(users, "PNPM_STORE_DIR", "/nonexistent/store"),
            mock.patch.object(users, "sh") as sh,
            contextlib.redirect_stdout(out),
        ):
            findings = users.doctor_node_stack("work")
        self.assertGreaterEqual(findings, 2)
        self.assertIn("shared pnpm store missing", out.getvalue())
        self.assertIn("env probe missing", out.getvalue())
        sh.assert_not_called()

    def test_probe_not_authorized(self):
        with tempfile.NamedTemporaryFile() as probe:
            def fake(cmd, **kw):
                return _cp(cmd, stderr="sudo: a password is required", rc=1)

            out = io.StringIO()
            with (
                mock.patch.object(users, "IS_MACOS", False),
                mock.patch.object(users, "ENV_PROBE_PATH", probe.name),
                mock.patch.object(users, "PNPM_STORE_DIR", "/nonexistent"),
                mock.patch.object(users, "agent_cwd", return_value=None),
                mock.patch.object(users, "sh", side_effect=fake),
                contextlib.redirect_stdout(out),
            ):
                findings = users.doctor_node_stack("work")
            self.assertIn("env probe not authorized", out.getvalue())
            self.assertGreaterEqual(findings, 2)

    def test_probe_output_reported(self):
        with tempfile.NamedTemporaryFile() as probe:
            def fake(cmd, **kw):
                return _cp(
                    cmd,
                    stdout="node v24.1.0\nnpm 11.0.0\nFAIL pnpm not installed\n",
                    rc=1,
                )

            out = io.StringIO()
            with (
                mock.patch.object(users, "IS_MACOS", False),
                mock.patch.object(users, "ENV_PROBE_PATH", probe.name),
                mock.patch.object(users, "PNPM_STORE_DIR", "/nonexistent"),
                mock.patch.object(users, "agent_cwd", return_value=None),
                mock.patch.object(users, "sh", side_effect=fake),
                contextlib.redirect_stdout(out),
            ):
                findings = users.doctor_node_stack("work")
            self.assertIn("node v24.1.0", out.getvalue())
            self.assertIn("pnpm not installed", out.getvalue())
            self.assertGreaterEqual(findings, 2)  # pnpm FAIL + store missing

    def test_store_mode_and_group_checked(self):
        with tempfile.TemporaryDirectory() as store:
            Path(store).chmod(0o775)  # group-writable but not setgid
            out = io.StringIO()
            with (
                mock.patch.object(users, "IS_MACOS", False),
                mock.patch.object(users, "PNPM_STORE_DIR", store),
                mock.patch.object(users, "ENV_PROBE_PATH", "/nonexistent"),
                contextlib.redirect_stdout(out),
            ):
                users.doctor_node_stack("work")
            self.assertIn("expected group=", out.getvalue())


class HomeSetupEnvTest(unittest.TestCase):
    def test_pnpm_store_dir_passed_to_setup_script(self):
        captured = {}

        def fake(cmd, *, sudo=False, check=True, capture=True, cwd=None):
            captured["cmd"] = list(cmd)
            return _cp(cmd)

        script = Path(__file__).resolve().parent.parent / "bsec" / "scripts" / "setup_home_agent.sh"
        with (
            mock.patch.object(users, "user_home", return_value="/Users/work"),
            mock.patch.object(users, "user_type_for", return_value="agent"),
            mock.patch.object(users, "sh", side_effect=fake),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            users._run_home_setup("work", {}, "create", str(script))
        env_args = [a for a in captured["cmd"] if a.startswith("PNPM_STORE_DIR=")]
        self.assertEqual(env_args, [f"PNPM_STORE_DIR={users.PNPM_STORE_DIR}"])


if __name__ == "__main__":
    unittest.main()
