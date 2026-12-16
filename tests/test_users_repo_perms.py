"""`bsec user doctor` repo-perms check — the shared-model drift report
(count of entries lacking group-write) and `--fix` repair via the
fix_perms triplet, plus linked-worktree gitdir/common-dir coverage.

Runs real git/find/chgrp against tmp repos — AGENT_GROUP is patched
to the test user's primary group so chgrp needs no sudo.
"""

import contextlib
import grp
import io
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bsec import users


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    )


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "file.txt").write_text("x\n")
    _git(path, "add", "file.txt")
    _git(path, "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-qm", "init")
    return path


def _missing_group_write(root: Path) -> int:
    n = 0
    for dirpath, dirnames, filenames in os.walk(root):
        for name in (*dirnames, *filenames):
            p = os.path.join(dirpath, name)
            st = os.lstat(p)
            if not stat.S_ISLNK(st.st_mode) and not st.st_mode & stat.S_IWGRP:
                n += 1
    return n


class DoctorRepoPermsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = _init_repo(self.root / "alpha")
        p = mock.patch.object(
            users, "AGENT_GROUP", grp.getgrgid(os.getgid()).gr_name
        )
        p.start()
        self.addCleanup(p.stop)

    def doctor(self, checkouts, fix=False, cfg=None, name="work"):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            n = users.doctor_repo_perms(name, checkouts, cfg, fix=fix)
        return n, buf.getvalue()

    def test_self_user_skips(self):
        n, out = self.doctor([self.repo], name=os.environ["USER"])
        self.assertEqual(n, 0)
        self.assertIn("self-user", out)

    def test_reports_drift_and_fix_repairs(self):
        (self.repo / "file.txt").chmod(0o600)
        n, out = self.doctor([self.repo])
        self.assertGreaterEqual(n, 1)
        self.assertIn("lack group-write", out)
        self.assertIn("--fix", out)
        n, out = self.doctor([self.repo], fix=True)
        self.assertIn("repaired", out)
        self.assertEqual(_missing_group_write(self.repo), 0)

    def test_clean_checkout_reports_ok(self):
        users._fix_perm_roots([str(self.repo)])
        n, out = self.doctor([self.repo])
        self.assertEqual(n, 0)
        self.assertIn("group-shared", out)

    def test_linked_worktree_reaches_common_dir(self):
        """A linked worktree's `.git` is a file — the shared object
        store lives in the main checkout; the scan+fix must reach it."""
        wt = self.root / "alpha-1"
        _git(self.repo, "worktree", "add", "-b", "side", str(wt))
        common = _git(
            wt, "rev-parse", "--git-common-dir"
        ).stdout.strip()
        common = Path(common if os.path.isabs(common) else wt / common)
        victim = common / "HEAD"
        victim.chmod(0o600)
        n, _ = self.doctor([wt])
        self.assertGreaterEqual(n, 1)
        self.doctor([wt], fix=True)
        self.assertTrue(victim.stat().st_mode & stat.S_IWGRP)

    def test_secretary_home_scans_gitdir_only(self):
        """kind: secretary-home keeps its stricter matrix — 644 config
        files in the worktree are BY DESIGN, not drift; only the
        gitdir is scanned."""
        home = _init_repo(self.root / "sec-home")
        cfg = {"agent": {"secretary": {"user": {
            "name": "secagent",
            "path": str(home),
            "repo": str(home),
        }}}}
        # 644 yaml — read-only BY DESIGN in the secretary matrix.
        (home / "config.yaml").write_text("a: 1\n")
        (home / "config.yaml").chmod(0o644)
        # Repair only the gitdir: the worktree config must NOT count.
        users._fix_perm_roots(users._perm_roots(home, worktree=False))
        n, out = self.doctor([home], cfg=cfg, name="secagent")
        self.assertEqual(n, 0)
        self.assertIn("group-shared", out)
        # ...and a degraded worktree file is still ignored (its mode
        # is intentional, not drift to repair).
        n, _ = self.doctor([home], cfg=cfg, name="secagent", fix=True)
        self.assertFalse(
            (home / "config.yaml").stat().st_mode & stat.S_IWGRP
        )


if __name__ == "__main__":
    unittest.main()
