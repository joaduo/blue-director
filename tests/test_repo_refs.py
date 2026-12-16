"""Unit tests for bluedirector/repo_refs.py — the shared "merged vs
ahead" ref probes the plan queue (merge detection) and the dispatch
divergence guard (unmerged-branch listing) both consult.

Real ``git`` against tmpdir repos — the probes are read-only
``git -C`` calls, so the fixtures are plain work repos plus bare
clones for the origin/HEAD path.

Run: .venv/bin/python -m unittest tests.test_repo_refs -v
"""

import subprocess
import tempfile
import unittest
from pathlib import Path

from bluedirector import repo_refs


def _git(*args, cwd=None):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True,
        check=True,
    )


def _init_repo(d: Path, branch: str = "main") -> None:
    """A repo on ``branch`` with one commit + identity configured."""
    d.mkdir(parents=True, exist_ok=True)
    _git("init", "-b", branch, cwd=d)
    _git("config", "user.email", "t@t", cwd=d)
    _git("config", "user.name", "t", cwd=d)
    (d / "f").write_text("one\n")
    _git("add", "f", cwd=d)
    _git("commit", "-m", "one", cwd=d)


def _commit_on(d: Path, branch: str, fname: str, base: str = "HEAD"):
    """A diverging commit on ``branch`` (created off ``base``)."""
    _git("checkout", "-b", branch, base, cwd=d)
    (d / fname).write_text(f"{fname}\n")
    _git("add", fname, cwd=d)
    _git("commit", "-m", fname, cwd=d)


class RepoSourceTest(unittest.TestCase):
    def test_local_path_is_local(self):
        loc, is_local = repo_refs.repo_source("/some/abs/repo")
        self.assertEqual(loc, "/some/abs/repo")
        self.assertTrue(is_local)
        loc, is_local = repo_refs.repo_source("~/repo")
        self.assertEqual(loc, str(Path("~/repo").expanduser()))
        self.assertTrue(is_local)
        loc, is_local = repo_refs.repo_source("./rel")
        self.assertTrue(is_local)
        self.assertTrue(Path(loc).is_absolute())

    def test_url_is_remote(self):
        self.assertEqual(
            repo_refs.repo_source("ssh://git@gitserver/p.git"),
            ("ssh://git@gitserver/p.git", False),
        )

    def test_empty_is_remote(self):
        self.assertEqual(repo_refs.repo_source(""), ("", False))
        self.assertEqual(repo_refs.repo_source("  "), ("", False))


class ArchivedBranchTest(unittest.TestCase):
    def test_namespaces(self):
        self.assertTrue(repo_refs.archived_branch("archive/feat"))
        self.assertTrue(repo_refs.archived_branch("DELETEME--feat"))
        self.assertFalse(repo_refs.archived_branch("feat"))
        self.assertFalse(repo_refs.archived_branch("archive"))


class DefaultBranchTest(unittest.TestCase):
    """``default_branch`` — the local-source and remote shapes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_local_source_reads_its_checked_out_branch(self):
        src = self.root / "src"
        _init_repo(src, branch="trunk")
        self.assertEqual(
            repo_refs.default_branch(src, str(src), True), "trunk"
        )

    def test_remote_reads_origin_head(self):
        src = self.root / "src"
        _init_repo(src, branch="main")
        clone = self.root / "clone"
        _git("clone", "--quiet", str(src), str(clone))
        self.assertEqual(
            repo_refs.default_branch(clone, "ssh://git@x/p.git", False),
            "main",
        )

    def test_remote_falls_back_to_main_master_probe(self):
        # A plain init repo has no origin/* — the local-branch probe
        # resolves the default name.
        d = self.root / "repo"
        _init_repo(d, branch="master")
        self.assertEqual(
            repo_refs.default_branch(d, "ssh://git@x/p.git", False),
            "master",
        )

    def test_unknown_repo_resolves_empty(self):
        d = self.root / "repo"
        _init_repo(d, branch="oddball")
        self.assertEqual(
            repo_refs.default_branch(d, "ssh://git@x/p.git", False), ""
        )

    def test_default_names(self):
        self.assertEqual(
            repo_refs.default_names("trunk"), {"trunk", "main", "master"}
        )
        self.assertEqual(
            repo_refs.default_names(""), {"main", "master"}
        )


class MainRefsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pdir = self.root / "repo"
        _init_repo(self.pdir)

    def test_verified_refs_only(self):
        name, refs = repo_refs.main_refs(
            self.pdir, "ssh://git@x/p.git", False
        )
        self.assertEqual(name, "main")
        # No origin/*, no bookkeeping mirror — the local branch only.
        self.assertEqual(refs, ["refs/heads/main"])

    def test_source_track_mirror_counts(self):
        src = self.root / "src"
        _init_repo(src)
        _git("remote", "add", "origin", str(src), cwd=self.pdir)
        _git("fetch", "--quiet", "origin", cwd=self.pdir)
        sha = _git(
            "rev-parse", "main", cwd=self.pdir
        ).stdout.strip()
        _git(
            "update-ref", f"{repo_refs.SOURCE_TRACK}/main", sha,
            cwd=self.pdir,
        )
        name, refs = repo_refs.main_refs(
            self.pdir, "ssh://git@x/p.git", False
        )
        self.assertEqual(name, "main")
        self.assertEqual(
            refs,
            [
                "refs/remotes/origin/main",
                f"{repo_refs.SOURCE_TRACK}/main",
                "refs/heads/main",
            ],
        )


class IsAncestorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pdir = self.root / "repo"
        _init_repo(self.pdir)
        _commit_on(self.pdir, "merged", "m")
        _git("checkout", "main", cwd=self.pdir)
        _git("merge", "--ff-only", "merged", cwd=self.pdir)
        _commit_on(self.pdir, "feat", "f", base="HEAD~1")
        _git("checkout", "main", cwd=self.pdir)

    def test_merged_head_is_ancestor(self):
        self.assertTrue(
            repo_refs.is_ancestor(
                self.pdir, "refs/heads/merged", ["refs/heads/main"]
            )
        )

    def test_diverged_head_is_not(self):
        self.assertFalse(
            repo_refs.is_ancestor(
                self.pdir, "refs/heads/feat", ["refs/heads/main"]
            )
        )

    def test_empty_refs_never_ancestor(self):
        self.assertFalse(
            repo_refs.is_ancestor(self.pdir, "refs/heads/main", [])
        )


class UnmergedBranchesTest(unittest.TestCase):
    """The divergence guard: local branches whose tip the default
    line hasn't seen — archived namespaces and the defaults
    themselves never block."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pdir = self.root / "repo"
        _init_repo(self.pdir)
        _commit_on(self.pdir, "merged", "m")
        _git("checkout", "main", cwd=self.pdir)
        _git("merge", "--ff-only", "merged", cwd=self.pdir)
        _commit_on(self.pdir, "feat", "f", base="HEAD~1")
        _commit_on(self.pdir, "archive/old", "a", base="HEAD~1")
        _commit_on(self.pdir, "DELETEME--junk", "j", base="HEAD~1")
        _git("checkout", "main", cwd=self.pdir)

    def test_lists_diverged_branches_only(self):
        refs = ["refs/heads/main"]
        self.assertEqual(
            repo_refs.unmerged_branches(self.pdir, refs, "main"),
            ["feat"],
        )

    def test_resolved_default_names_excluded(self):
        # A custom default still excludes main/master — every name
        # treated as the main line is skipped.
        _git("branch", "-m", "main", "trunk", cwd=self.pdir)
        refs = ["refs/heads/trunk"]
        self.assertEqual(
            repo_refs.unmerged_branches(self.pdir, refs, "trunk"),
            ["feat"],
        )

    def test_empty_refs_returns_none(self):
        self.assertIsNone(
            repo_refs.unmerged_branches(self.pdir, [], "main")
        )

    def test_missing_dir_returns_none(self):
        gone = self.root / "nope"
        self.assertIsNone(repo_refs.local_branches(gone))
        self.assertIsNone(
            repo_refs.unmerged_branches(
                gone, ["refs/heads/main"], "main"
            )
        )

    def test_non_repo_returns_none(self):
        plain = self.root / "plain"
        plain.mkdir()
        self.assertIsNone(repo_refs.local_branches(plain))
        self.assertIsNone(
            repo_refs.unmerged_branches(
                plain, ["refs/heads/main"], "main"
            )
        )

    def test_main_refs_of_a_non_repo_degrade_empty(self):
        plain = self.root / "plain"
        plain.mkdir()
        name, refs = repo_refs.main_refs(
            plain, "ssh://git@x/p.git", False
        )
        self.assertEqual(name, "")
        self.assertEqual(refs, [])


if __name__ == "__main__":
    unittest.main()
