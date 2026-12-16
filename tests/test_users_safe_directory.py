"""git safe.directory support in bsec: the libexec helper template
(executed for real against a throwaway HOME), its sudoers pin, and
`bsec user doctor`'s per-checkout ownership check.

The helper re-derives HOME from dscl/getent — both are faked on PATH
so the real ~/.gitconfig is never touched."""

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bsec import users


def _cp(cmd, stdout="", stderr="", rc=0):
    return subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr=stderr)


class HelperTemplateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        bindir = self.root / "bin"
        bindir.mkdir()
        for tool, out in (
            ("dscl", f"NFSHomeDirectory: {self.home}"),
            ("getent", f"x:x:1:1::{self.home}:/bin/sh"),
        ):
            p = bindir / tool
            p.write_text(f"#!/bin/sh\necho '{out}'\n")
            p.chmod(0o755)
        self.helper = self.root / "git-safe-directory"
        self.helper.write_text(users.SAFE_DIR_TEMPLATE)
        self.helper.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{bindir}:{os.environ['PATH']}",
            # Must be ignored: the helper unsets it.
            "GIT_CONFIG_GLOBAL": str(self.root / "hijack"),
        }
        self.repo = self.root / "repo"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)

    def helper_run(self, *args):
        return subprocess.run(
            [str(self.helper), *args], env=self.env,
            capture_output=True, text=True,
        )

    def entries(self):
        return self.helper_run("list").stdout.split()

    def test_add_is_idempotent_and_writes_agent_home(self):
        r = self.helper_run("add", str(self.repo), f"{self.repo}/")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.entries(), [str(self.repo)])
        self.assertIn("present", r.stdout)
        gitconfig = self.home / ".gitconfig"
        self.assertTrue(gitconfig.is_file())
        self.assertFalse(gitconfig.stat().st_mode & 0o022)  # not g/o-writable
        self.assertFalse((self.root / "hijack").exists())

    def test_add_resolves_symlinks(self):
        link = self.root / "link"
        link.symlink_to(self.repo)
        self.assertEqual(self.helper_run("add", str(link)).returncode, 0)
        self.assertEqual(self.entries(), [str(self.repo)])

    def test_add_wildcard(self):
        self.helper_run("add", "*")
        self.helper_run("add", "*")
        self.assertEqual(self.entries(), ["*"])

    def test_add_rejects_bad_paths(self):
        for bad in ("relative", str(self.root / "missing"), "/tmp/a\nb"):
            self.assertNotEqual(self.helper_run("add", bad).returncode, 0, bad)
        self.assertEqual(self.entries(), [])

    def test_check_reports_per_path(self):
        r = self.helper_run("check", str(self.repo), str(self.root / "missing"))
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"ok {self.repo}", r.stdout)

    def test_usage_errors(self):
        self.assertEqual(self.helper_run().returncode, 64)
        self.assertEqual(self.helper_run("bogus").returncode, 64)
        self.assertEqual(self.helper_run("add").returncode, 64)


class SudoersTest(unittest.TestCase):
    def test_fragment_pins_helper(self):
        with mock.patch.object(users, "user_home", return_value="/Users/myuser"):
            frag = users.sudoers_fragment("work", "/path/devin")
        self.assertIn(f"{users.SAFE_DIR_PATH} *", frag)

    def test_helper_shipped_in_libexec(self):
        self.assertIn("git-safe-directory", users.LIBEXEC_FILES)


class DoctorSafeDirectoryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.helper = self.root / "git-safe-directory"
        self.helper.write_text("")
        p = mock.patch.object(users, "SAFE_DIR_PATH", str(self.helper))
        p.start()
        self.addCleanup(p.stop)

    def doctor(self, fake, checkouts, fix=False):
        calls = []

        def sh(cmd, **kw):
            calls.append(cmd)
            return fake(cmd)

        with (
            mock.patch.object(users, "sh", side_effect=sh),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            n = users.doctor_safe_directories("work", checkouts, fix=fix)
        return n, calls

    def test_all_ok(self):
        n, calls = self.doctor(lambda c: _cp(c, stdout="ok /p/a\n"), [Path("/p/a")])
        self.assertEqual(n, 0)
        self.assertEqual(
            calls, [["sudo", "-n", "-u", "work", str(self.helper), "check", "/p/a"]]
        )

    def test_failure_without_fix_is_reported(self):
        out = "ok /p/a\nFAIL /p/b: fatal: detected dubious ownership\n"
        n, calls = self.doctor(lambda c: _cp(c, stdout=out, rc=1),
                               [Path("/p/a"), Path("/p/b")])
        self.assertEqual(n, 1)
        self.assertEqual(len(calls), 1)

    def test_fix_registers_failed_paths(self):
        state = {"fixed": False}

        def fake(cmd):
            if cmd[5] == "add":
                state["fixed"] = True
                return _cp(cmd, stdout="added /p/b\n")
            if state["fixed"]:
                return _cp(cmd, stdout="ok /p/b\n")
            return _cp(cmd, stdout="FAIL /p/b: fatal: dubious\n", rc=1)

        n, calls = self.doctor(fake, [Path("/p/b")], fix=True)
        self.assertEqual(n, 0)
        self.assertEqual([c[5] for c in calls], ["check", "add", "check"])
        self.assertEqual(calls[1][6:], ["/p/b"])

    def test_missing_helper(self):
        self.helper.unlink()
        n, calls = self.doctor(lambda c: _cp(c), [Path("/p/a")])
        self.assertEqual((n, calls), (1, []))

    def test_unauthorized_sudo(self):
        n, _ = self.doctor(
            lambda c: _cp(c, stderr="sudo: a password is required", rc=1),
            [Path("/p/a")],
        )
        self.assertEqual(n, 1)


class AgentCheckoutsTest(unittest.TestCase):
    def test_discovers_clones_and_worktrees(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            root = home / "work-projects"
            (root / "alpha" / ".git").mkdir(parents=True)
            (root / "alpha-1").mkdir()
            (root / "alpha-1" / ".git").write_text("gitdir: x\n")
            (root / "notes").mkdir()
            cfg = {"agent": {"runner": {"agent_users": {
                "work": {"path": "~/work-projects", "projects": {}},
            }}}}
            found = users.agent_checkouts("work", str(home), cfg)
            self.assertEqual([p.name for p in found], ["alpha", "alpha-1"])
            # No config -> ~/projects default (absent here -> empty).
            self.assertEqual(users.agent_checkouts("work", str(home), None), [])


if __name__ == "__main__":
    unittest.main()
