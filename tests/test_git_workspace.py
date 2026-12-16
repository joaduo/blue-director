"""Unit tests for bluedirector/git_workspace.py — the secretary-side
scratch git workspace (docker runtime): the env-var workspace
lookup, ``scratch_checkout``'s clone/refuse paths and the
``blue-gitserver-delete-merged`` wire verb.

The ssh transport is mocked at ``subprocess.run``; ``scratch_checkout``
clones for real from a ``file://`` URL (a non-local-path source the
guard accepts).

Run: .venv/bin/python -m unittest tests.test_git_workspace -v
"""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bluedirector import git_workspace


def _proc(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, stdout=out, stderr=err)


def _git(*args, cwd=None):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True,
        check=True,
    )


def _bare_source(root: Path) -> Path:
    """A bare 'gitserver' repo with one commit on main."""
    src = root / "src"
    src.mkdir()
    _git("init", "-b", "main", cwd=src)
    _git("config", "user.email", "t@t", cwd=src)
    _git("config", "user.name", "t", cwd=src)
    (src / "f").write_text("one\n")
    _git("add", "f", cwd=src)
    _git("commit", "-m", "one", cwd=src)
    bare = root / "src.git"
    _git("clone", "--bare", "--quiet", str(src), str(bare))
    return bare


class WorkspaceTest(unittest.TestCase):
    def test_unset_is_none(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(git_workspace.workspace())

    def test_set_returns_expanded_path(self):
        with mock.patch.dict(
            "os.environ", {git_workspace.ENV_VAR: "~/ws"}
        ):
            self.assertEqual(
                git_workspace.workspace(), Path("~/ws").expanduser()
            )

    def test_blank_is_none(self):
        with mock.patch.dict(
            "os.environ", {git_workspace.ENV_VAR: "   "}
        ):
            self.assertIsNone(git_workspace.workspace())


class ScratchCheckoutTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ws = self.root / "ws"

    def _env(self):
        return mock.patch.dict(
            "os.environ", {git_workspace.ENV_VAR: str(self.ws)}
        )

    def test_workspace_unset_is_none(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(
                git_workspace.scratch_checkout("p", "ssh://git@h/p.git")
            )

    def test_empty_src_is_none(self):
        with self._env():
            self.assertIsNone(git_workspace.scratch_checkout("p", ""))
            self.assertIsNone(git_workspace.scratch_checkout("p", "   "))

    def test_local_path_src_refused(self):
        # Inside the container host paths don't exist — refused, and
        # the dir is never created.
        with self._env():
            self.assertIsNone(
                git_workspace.scratch_checkout("p", "/host/path/p.git")
            )
            self.assertIsNone(
                git_workspace.scratch_checkout("p", "~/p.git")
            )
        self.assertFalse(self.ws.exists())

    def test_existing_non_git_dir_never_clobbered(self):
        stray = self.ws / "p"
        stray.mkdir(parents=True)
        (stray / "file").write_text("x")
        with self._env():
            self.assertIsNone(
                git_workspace.scratch_checkout("p", "file:///nope.git")
            )
        self.assertTrue((stray / "file").exists())

    def test_clone_failure_is_none(self):
        with self._env():
            self.assertIsNone(
                git_workspace.scratch_checkout(
                    "p", "file:///nonexistent-9f3d2/p.git"
                )
            )

    def test_clone_then_refetch(self):
        bare = _bare_source(self.root)
        url = f"file://{bare}"
        with self._env():
            d = git_workspace.scratch_checkout("p", url)
            self.assertEqual(d, self.ws / "p")
            self.assertTrue((d / ".git").exists())
            # Second call fetches instead of re-cloning.
            self.assertEqual(git_workspace.scratch_checkout("p", url), d)


class DeleteMergedBranchTest(unittest.TestCase):
    def test_branch_required(self):
        with self.assertRaises(ValueError):
            git_workspace.delete_merged_branch("ssh://git@gitserver/p.git", "")

    def test_non_ssh_source_refused(self):
        for repo in ("/local/p.git", "https://gitserver/p.git", ""):
            with self.assertRaises(ValueError, msg=repo):
                git_workspace.delete_merged_branch(repo, "feat")

    def test_non_store_host_refused(self):
        with self.assertRaises(ValueError):
            git_workspace.delete_merged_branch(
                "ssh://git@evil.example/p.git", "feat"
            )

    def test_non_bare_path_refused(self):
        with self.assertRaises(ValueError):
            git_workspace.delete_merged_branch(
                "ssh://git@gitserver/p", "feat"
            )

    def test_wire_verb_and_result(self):
        captured = []

        def fake_run(argv, **kw):
            captured.append(argv)
            return _proc(0, "deleted feat (merged into main) in p.git")

        with mock.patch.object(
            git_workspace.subprocess, "run", side_effect=fake_run
        ):
            out = git_workspace.delete_merged_branch(
                "ssh://git@host.docker.internal:8901/p.git", "feat"
            )
        argv = captured[0]
        self.assertEqual(argv[0], "ssh")
        self.assertIn("-p", argv)
        self.assertIn("8901", argv)
        self.assertIn("git@host.docker.internal", argv)
        self.assertEqual(
            argv[-1],
            f"{git_workspace.DELETE_MERGED_VERB} p.git feat",
        )
        self.assertEqual(out["deleted"], "feat")
        self.assertEqual(out["repo"], "p.git")

    def test_refusal_raises(self):
        with mock.patch.object(
            git_workspace.subprocess,
            "run",
            return_value=_proc(1, "", "feat is not merged"),
        ), self.assertRaisesRegex(RuntimeError, "not merged"):
            git_workspace.delete_merged_branch(
                "ssh://git@gitserver/p.git", "feat"
            )


if __name__ == "__main__":
    unittest.main()
