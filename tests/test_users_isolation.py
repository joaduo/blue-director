"""bsec.users isolation audit — caller-home perms, broad groups,
probe output mapping, runas argv, sudoers fragment pinning.

Everything privileged is mocked: `users.sh` stands in for
sudo/dscl/id invocations, so no real sudo or OS users are needed.
"""

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from bsec import users


def _cp(cmd, stdout="", stderr="", rc=0):
    return subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr=stderr)


def _sh_dispatch(probe_stdout="", probe_stderr="", groups="blueagents", ls_lde=None, id_g="401"):
    """Fake `users.sh` dispatching on the argv it receives."""

    def fake(cmd, *, sudo=False, check=True, capture=True, cwd=None):
        if cmd[:2] == ["id", "-nG"]:
            return _cp(cmd, stdout=f"{groups}\n")
        if cmd[:2] == ["id", "-g"]:
            return _cp(cmd, stdout=f"{id_g}\n")
        if cmd[:2] == ["ls", "-lde"]:
            return _cp(cmd, stdout=ls_lde or "drwx------ 1 u g 0 Jan  1 00:00 /h\n 0: group:everyone deny delete\n")
        if sudo and "-n" in cmd and "-u" in cmd:  # probe invocation
            return _cp(cmd, stdout=probe_stdout, stderr=probe_stderr, rc=1 if probe_stderr else 0)
        if sudo and cmd[:1] == ["dscl"]:
            return _cp(cmd)
        return _cp(cmd)

    return fake


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.home = self.base / "myuser"
        self.home.mkdir()
        self.probe = self.base / "check-permissions"
        self.probe.write_text("#!/bin/sh\n")
        self.probe_p = mock.patch.object(users, "PROBE_PATH", str(self.probe))
        self.probe_p.start()
        self.addCleanup(self.probe_p.stop)

    def _audit(self, fix=False, **kw):
        out = io.StringIO()
        with mock.patch.object(users, "sh", side_effect=_sh_dispatch(**kw)):
            with contextlib.redirect_stdout(out):
                findings = users.audit_caller_isolation(
                    "work", fix=fix, home=str(self.home)
                )
        return findings, out.getvalue()

    def test_clean_home_no_findings(self):
        self.home.chmod(0o700)
        findings, out = self._audit()
        self.assertEqual(findings, 0)
        self.assertIn("owner-only", out)

    def test_loose_mode_warns(self):
        self.home.chmod(0o750)
        findings, out = self._audit()
        self.assertGreaterEqual(findings, 1)
        self.assertIn("chmod go-rwx", out)

    def test_fix_chmods_home(self):
        self.home.chmod(0o755)
        self._audit(fix=True)
        self.assertEqual(self.home.stat().st_mode & 0o777, 0o700)

    def test_probe_leaks_are_listed(self):
        self.home.chmod(0o700)
        leaks = f"{self.home}/src\n{self.home}/.config\n"
        findings, out = self._audit(probe_stdout=leaks)
        self.assertGreaterEqual(findings, 1)
        self.assertIn("2 path(s)", out)
        self.assertIn(f"{self.home}/src", out)

    def test_probe_empty_means_isolated(self):
        self.home.chmod(0o700)
        findings, out = self._audit(probe_stdout="")
        self.assertIn("cannot read anything", out)

    def test_probe_not_authorized(self):
        self.home.chmod(0o700)
        _, out = self._audit(probe_stderr="sudo: a password is required")
        self.assertIn("probe not authorized", out)

    def test_broad_group_membership_warns(self):
        self.home.chmod(0o700)
        findings, out = self._audit(groups="staff blueagents")
        self.assertGreaterEqual(findings, 1)
        self.assertIn("staff", out)

    @unittest.skipUnless(users.IS_MACOS, "ACL check is macOS-only")
    def test_extra_acls_warn(self):
        self.home.chmod(0o700)
        lde = "drwx------+ 1 u g 0 Jan  1 00:00 /h\n 0: group:everyone deny delete\n 1: user:friend allow read\n"
        findings, out = self._audit(ls_lde=lde)
        self.assertGreaterEqual(findings, 1)
        self.assertIn("extra ACLs", out)


class GroupAndFragmentTest(unittest.TestCase):
    @unittest.skipUnless(users.IS_MACOS, "dscl parsing is macOS-only")
    def test_group_gid_parses_dscl(self):
        def fake(cmd, **kw):
            return _cp(cmd, stdout="PrimaryGroupID: 401\n")

        with mock.patch.object(users, "sh", side_effect=fake):
            self.assertEqual(users.group_gid(), 401)

    @unittest.skipUnless(users.IS_MACOS, "the repair path is dscl (macOS-only)")
    def test_ensure_primary_group_repairs_with_fix(self):
        calls = []

        def fake(cmd, *, sudo=False, check=True, capture=True, cwd=None):
            calls.append((list(cmd), sudo))
            if cmd[:2] == ["id", "-g"]:
                return _cp(cmd, stdout="20\n")
            return _cp(cmd)

        with (
            mock.patch.object(users, "sh", side_effect=fake),
            mock.patch.object(users, "group_gid", return_value=401),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            users.ensure_primary_group("work", fix=True)

        dscl = [c for c, sudo in calls if sudo and c[:2] == ["dscl", "."]]
        self.assertTrue(
            any("PrimaryGroupID" in c and "401" in c for c in dscl),
            f"expected PrimaryGroupID repair, got {dscl}",
        )

    def test_sudoers_fragment_pins_probe(self):
        with mock.patch.object(users, "user_home", return_value="/Users/myuser"):
            frag = users.sudoers_fragment("work", "/path/devin")
        self.assertIn(
            f"{users.PROBE_PATH} /Users/myuser", frag,
        )
        self.assertIn("NOPASSWD", frag)

    def test_sudoers_env_keep_matches_allowlist(self):
        """env_keep is generated from blue_agent.session_env — the same
        source the broker's spawn filter and the libexec scrub use.
        No hand-maintained list, no broad *_KEY/*_TOKEN wildcards."""
        from blue_agent.session_env import sudoers_env_keep

        for claude in (None, "/path/claude"):
            frag = users.sudoers_fragment(
                "work", "/path/devin", claude=claude
            )
            self.assertIn(f'env_keep += "{sudoers_env_keep()}"', frag)
        frag = users.sudoers_fragment("work", "/path/devin")
        for wildcard in ("*_KEY", "*_TOKEN", "*_SECRET", "PKEEPER"):
            self.assertNotIn(wildcard, frag)


class RunasTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wrapper = Path(self.tmp.name) / "devin-acp"

    def test_runas_uses_wrapper_when_installed(self):
        self.wrapper.write_text("#!/bin/sh\n")
        with mock.patch.object(users, "WRAPPER_PATH", str(self.wrapper)):
            argv = users.runas_argv("work", ["ls", "-la"])
        self.assertEqual(argv, ["sudo", "-u", "work", str(self.wrapper), "ls", "-la"])

    def test_runas_falls_back_without_wrapper(self):
        with mock.patch.object(users, "WRAPPER_PATH", str(self.wrapper)):
            argv = users.runas_argv("work", ["id"])
        self.assertEqual(argv, ["sudo", "-u", "work", "id"])

    def test_runas_requires_cmd(self):
        with self.assertRaises(users.BsecError):
            users.cmd_user_runas("work", [], None)


class AgentCwdTest(unittest.TestCase):
    """agent_cwd — neutral working dir for `sudo -u <agent>` spawns."""

    def setUp(self):
        users._AGENT_CWD_NOTED.clear()

    def test_prefers_agent_home(self):
        with tempfile.TemporaryDirectory() as home:
            out = io.StringIO()
            with (
                mock.patch.object(users, "user_home", return_value=home),
                contextlib.redirect_stdout(out),
            ):
                self.assertEqual(users.agent_cwd("work"), home)
            self.assertIn(f"note: running as work from {home}", out.getvalue())

    def test_falls_back_to_tmp(self):
        out = io.StringIO()
        with (
            mock.patch.object(users, "user_home", return_value=None),
            contextlib.redirect_stdout(out),
        ):
            self.assertEqual(users.agent_cwd("work"), "/tmp")

    def test_falls_back_when_home_unusable(self):
        with (
            mock.patch.object(users, "user_home",
                              return_value="/definitely-not-a-dir"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(users.agent_cwd("work"), "/tmp")

    def test_announces_once_per_name_dir(self):
        with tempfile.TemporaryDirectory() as home:
            out = io.StringIO()
            with (
                mock.patch.object(users, "user_home", return_value=home),
                contextlib.redirect_stdout(out),
            ):
                users.agent_cwd("work")
                users.agent_cwd("work")
            self.assertEqual(out.getvalue().count("note: running as work"), 1)

    def test_silent_when_already_neutral(self):
        cwd = os.getcwd()
        out = io.StringIO()
        with (
            mock.patch.object(users, "user_home", return_value=cwd),
            contextlib.redirect_stdout(out),
        ):
            self.assertEqual(users.agent_cwd("work"), cwd)
        self.assertNotIn("note:", out.getvalue())

    def test_runas_honors_explicit_cwd(self):
        with tempfile.TemporaryDirectory() as d:
            with (
                mock.patch.object(users, "user_exists", return_value=True),
                mock.patch.object(users, "WRAPPER_PATH", "/nonexistent"),
                mock.patch.object(users.subprocess, "run") as run,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                run.return_value = subprocess.CompletedProcess([], 0)
                users.cmd_user_runas("work", ["pwd"], d)
            self.assertEqual(run.call_args.kwargs["cwd"], d)

    def test_runas_defaults_to_agent_cwd(self):
        with tempfile.TemporaryDirectory() as home:
            with (
                mock.patch.object(users, "user_exists", return_value=True),
                mock.patch.object(users, "WRAPPER_PATH", "/nonexistent"),
                mock.patch.object(users, "user_home", return_value=home),
                mock.patch.object(users.subprocess, "run") as run,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                run.return_value = subprocess.CompletedProcess([], 0)
                users.cmd_user_runas("work", ["pwd"], None)
            self.assertEqual(run.call_args.kwargs["cwd"], home)


if __name__ == "__main__":
    unittest.main()
