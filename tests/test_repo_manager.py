"""bluedirector RepoManager — the director-side git actor for
docker_git: secagent, a thin caller over scripts/repo/blue-repo.

Validation (managed user/project allowlist, checkout names confined
to the mounted root, gitserver-only remotes) plus real-git
prepare/publish/pull against a local-path "remote" — the same code
path ssh://git@gitserver/<p>.git takes, minus the transport — and a
direct-script parity check: what the module returns is what
`blue-repo` prints for the same args.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from bluedirector.sidecar_client import BlueApiError
from bluedirector.repo_manager import RepoManager
from blue_agent.journal import JournalStore, journal_path


REPO_SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "repo" / "blue-repo"
)


def _run(cwd, *args):
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
        },
    )


def _bare_repo(root: Path, name: str = "p.git") -> Path:
    """A bare 'gitserver' repo seeded with one commit on main."""
    bare = root / name
    seed = root / "seed"
    subprocess.run(
        ["git", "init", "--bare", str(bare)], check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "init", str(seed)], check=True, capture_output=True
    )
    _run(seed, "checkout", "-b", "main")
    (seed / "f.txt").write_text("hi\n")
    _run(seed, "add", "f.txt")
    _run(seed, "commit", "-m", "seed")
    _run(seed, "remote", "add", "origin", str(bare))
    _run(seed, "push", "origin", "main")
    _run(bare, "symbolic-ref", "HEAD", "refs/heads/main")
    return bare


class RepoManagerTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for tool in ("git", "bash"):
            if shutil.which(tool) is None:
                raise unittest.SkipTest(f"{tool} not on PATH")
        if not REPO_SCRIPT.is_file():
            raise unittest.SkipTest("scripts/repo/blue-repo missing")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.src_root = self.root / "src"
        self.src_root.mkdir()
        self.bare = _bare_repo(self.src_root)
        self.projects_root = self.root / "projects"
        self.projects_root.mkdir()
        self.users = {
            "w1": {
                "projects_root": str(self.projects_root),
                "projects": {
                    "p": {"repo": str(self.bare)},
                },
            }
        }
        self.mgr = RepoManager(self.users)

    def script(self, *args) -> tuple[int, dict | None, str]:
        """blue-repo direct — (rc, parsed stdout JSON, stderr text)
        for the parity checks."""
        proc = subprocess.run(
            ["bash", str(REPO_SCRIPT), *args],
            capture_output=True, text=True,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        try:
            out = json.loads(proc.stdout or "")
        except json.JSONDecodeError:
            out = None
        return proc.returncode, out, proc.stderr.strip()

    def mark_busy(self, d: Path):
        """A provably-live session journal inside the checkout — an
        unresolved permission_request derives `waiting_permission`
        (journals on disk never read `running`; that's live state)."""
        store = JournalStore.create(
            journal_path(d, "devin", "devin-x-0001"),
            {"blue_id": "devin-x-0001"},
        )
        store.add_event(
            "devin-x-0001",
            "permission_request",
            {"request_id": "r1"},
        )


class ValidationTest(RepoManagerTestBase):
    def test_unknown_user_and_project_are_404(self):
        with self.assertRaises(BlueApiError) as e:
            self.mgr.prepare("ghost", "p")
        self.assertEqual(e.exception.status_code, 404)
        self.assertEqual(e.exception.detail["code"], "unknown_user")
        with self.assertRaises(BlueApiError) as e:
            self.mgr.prepare("w1", "nope")
        self.assertEqual(e.exception.status_code, 404)
        self.assertEqual(
            e.exception.detail["code"], "unknown_project"
        )

    def test_unmounted_projects_root_fails(self):
        self.projects_root.rmdir()
        with self.assertRaises(BlueApiError) as e:
            self.mgr.prepare("w1", "p")
        self.assertEqual(e.exception.detail["code"], "volume_missing")

    def test_remote_must_be_gitserver_project_repo(self):
        # ssh URLs to the core-net gitserver pass validation — they
        # fail later on transport (the host is unreachable here),
        # proving the check accepted the URL.
        users = {
            "w1": {
                "projects_root": str(self.projects_root),
                "projects": {
                    "p": {"repo": "ssh://git@gitserver/p.git"},
                },
            }
        }
        # BatchMode keeps the clone's ssh attempt from ever
        # prompting — the host just fails fast.
        self.addCleanup(os.environ.pop, "GIT_SSH_COMMAND")
        os.environ["GIT_SSH_COMMAND"] = (
            "ssh -o BatchMode=yes -o ConnectTimeout=2 "
            "-o StrictHostKeyChecking=no"
        )
        mgr = RepoManager(users)
        with self.assertRaises(BlueApiError) as e:
            mgr.prepare("w1", "p")
        self.assertEqual(e.exception.detail["code"], "clone_failed")
        for repo in (
            "ssh://git@gitserver/other.git",       # wrong repo name
            "ssh://git@evil.example/p.git",        # wrong host
            "https://gitserver/p.git",             # not ssh
            "git@gitserver:",                      # empty path
        ):
            bad = RepoManager(
                {
                    "w1": {
                        "projects_root": str(self.projects_root),
                        "projects": {"p": {"repo": repo}},
                    }
                }
            )
            with self.assertRaises(BlueApiError, msg=repo) as e:
                bad.prepare("w1", "p")
            self.assertEqual(
                e.exception.detail["code"], "invalid_remote", repo
            )

    def test_checkout_names_stay_inside_the_root(self):
        for name in ("../escape", "p/../escape", "p/../../x",
                     "evil-1", "p-x", "p-1/x", "/tmp/x"):
            with self.assertRaises(BlueApiError, msg=name):
                self.mgr.commit("w1", "p", checkout=name)

    def test_missing_script_is_repo_manager_disabled(self):
        import os as _os

        old = _os.environ.get("BLUE_REPO_SCRIPT")
        _os.environ["BLUE_REPO_SCRIPT"] = "/nonexistent/blue-repo"
        self.addCleanup(
            lambda: _os.environ.__setitem__(
                "BLUE_REPO_SCRIPT", old
            ) if old else _os.environ.pop("BLUE_REPO_SCRIPT")
        )
        with self.assertRaises(BlueApiError) as e:
            self.mgr.prepare("w1", "p")
        self.assertEqual(
            e.exception.detail["code"], "repo_manager_disabled"
        )


class ManagedMapTest(RepoManagerTestBase):
    def test_from_agent_users_builds_docker_only_map(self):
        mgr = RepoManager.from_agent_users(
            {
                "w1": {
                    "runtime": "docker",
                    "path": "projects",
                    "projects": {"p": {"repo": "/r"}},
                },
                "w2": {
                    "runtime": "docker",
                    "projects": {"q": {"repo": "/r2"}},
                },
                "h1": {"runtime": "host",
                       "projects": {"x": {"repo": "/x"}}},
            }
        )
        self.assertEqual(sorted(mgr._users), ["w1", "w2"])
        self.assertEqual(
            mgr._users["w1"]["projects_root"], "/home/w1/projects"
        )
        # `path` unset defaults to ~/projects under /home/<user>.
        self.assertEqual(
            mgr._users["w2"]["projects_root"], "/home/w2/projects"
        )
        self.assertEqual(
            mgr._users["w1"]["projects"]["p"]["repo"], "/r"
        )


class CleanupTest(RepoManagerTestBase):
    """cleanup — the managed post-merge housekeeping verb (LOCAL
    only: the store keeps ``<agent>/<branch>`` + ``session/*``)."""

    def setUp(self):
        super().setUp()
        self.mgr.prepare("w1", "p")
        self.pdir = self.projects_root / "p"

    def _seed_merged_and_unmerged(self):
        """feat published + merged into the store's default; wip is
        local-only and unmerged."""
        _run(self.pdir, "checkout", "-b", "feat")
        (self.pdir / "f2.txt").write_text("work\n")
        _run(self.pdir, "add", "f2.txt")
        _run(self.pdir, "commit", "-m", "feat work")
        _run(self.pdir, "push", "origin", "feat:refs/heads/w1/feat")
        _run(self.pdir, "push", "origin", "feat:main")
        _run(self.pdir, "checkout", "main")
        _run(self.pdir, "checkout", "-b", "wip")
        (self.pdir / "w2.txt").write_text("wip\n")
        _run(self.pdir, "add", "w2.txt")
        _run(self.pdir, "commit", "-m", "wip")
        _run(self.pdir, "checkout", "feat")

    def test_cleanup_prunes_merged_and_lands_on_default(self):
        self._seed_merged_and_unmerged()
        out = self.mgr.cleanup(
            "w1", "p", branches=["feat", "wip", "ghost"]
        )
        self.assertEqual(out["action"], "cleanup")
        self.assertEqual(out["default"], "main")
        self.assertEqual(out["deleted"], ["feat"])
        skipped = {s["branch"]: s["reason"] for s in out["skipped"]}
        self.assertIn("not merged", skipped["wip"])
        self.assertEqual(skipped["ghost"], "no local ref")
        cur = _run(
            self.pdir, "branch", "--show-current"
        ).stdout.strip()
        self.assertEqual(cur, "main")
        # The landed default fast-forwarded to the store tip.
        self.assertEqual(
            _run(self.pdir, "rev-parse", "main").stdout.strip(),
            _run(self.bare, "rev-parse", "main").stdout.strip(),
        )
        names = [b["name"] for b in out["branches"]]
        self.assertNotIn("feat", names)
        self.assertIn("wip", names)
        # The store keeps its refs — cleanup never pushes.
        self.assertEqual(
            _run(self.bare, "rev-parse", "refs/heads/w1/feat")
            .stdout.strip(),
            _run(self.bare, "rev-parse", "main").stdout.strip(),
        )

    def test_cleanup_keep_branch_keeps_checked_out(self):
        # --keep-branch: no switch, merged locals still drop — the
        # checked-out branch itself is skipped, never deleted.
        self._seed_merged_and_unmerged()
        out = self.mgr.cleanup(
            "w1", "p", branches=["feat", "wip"], keep_branch=True
        )
        self.assertEqual(out["action"], "cleanup")
        self.assertEqual(out["before_branch"], "feat")
        self.assertEqual(out["after_branch"], "feat")
        # feat is merged store-side but checked out — kept.
        skipped = {s["branch"]: s["reason"] for s in out["skipped"]}
        self.assertIn("checked out", skipped["feat"])
        self.assertIn("not merged", skipped["wip"])
        self.assertEqual(
            _run(self.pdir, "branch", "--show-current").stdout.strip(),
            "feat",
        )

    def test_cleanup_keep_branch_deletes_merged_off_head(self):
        # A merged local branch that is NOT an ancestor of the kept
        # branch still drops — store-side ancestry is the verdict.
        self._seed_merged_and_unmerged()
        _run(self.pdir, "checkout", "-b", "other", "main")
        (self.pdir / "o.txt").write_text("o\n")
        _run(self.pdir, "add", "o.txt")
        _run(self.pdir, "commit", "-m", "other")
        out = self.mgr.cleanup(
            "w1", "p", branches=["feat"], keep_branch=True
        )
        self.assertEqual(out["deleted"], ["feat"])
        self.assertEqual(
            _run(self.pdir, "branch", "--show-current").stdout.strip(),
            "other",
        )
        names = [b["name"] for b in out["branches"]]
        self.assertNotIn("feat", names)

    def test_cleanup_refuses_busy_checkout(self):
        self.mark_busy(self.pdir)
        with self.assertRaises(BlueApiError) as e:
            self.mgr.cleanup("w1", "p", branches=["x"])
        self.assertEqual(e.exception.detail["code"], "checkout_busy")

    def test_cleanup_parity(self):
        self._seed_merged_and_unmerged()
        via_mgr = self.mgr.cleanup("w1", "p", branches=["feat"])
        # Re-seed feat so the direct call sees the same state.
        _run(
            self.pdir, "branch", "feat",
            _run(self.bare, "rev-parse", "main").stdout.strip(),
        )
        _run(self.pdir, "checkout", "feat")
        rc, via_script, err = self.script(
            "cleanup",
            "--root", str(self.projects_root),
            "--project", "p",
            "--repo", str(self.bare),
            "--checkout", "main",
            "--branch", "feat",
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(via_script["deleted"], via_mgr["deleted"])
        self.assertEqual(via_script["default"], via_mgr["default"])


class PrepareTest(RepoManagerTestBase):
    def test_clone_then_fetch(self):
        res = self.mgr.prepare("w1", "p")
        pdir = self.projects_root / "p"
        self.assertEqual(res["cwd"], str(pdir))
        self.assertEqual(res["checkout"], "main")
        self.assertFalse(res["worktree"])
        self.assertTrue((pdir / ".git").is_dir())
        self.assertEqual(res["source"]["default_ref"], "origin/main")
        # Second prepare: no re-clone, fetch runs.
        res = self.mgr.prepare("w1", "p")
        self.assertTrue(res["fetched"])
        self.assertFalse(res["created"])

    def test_auto_worktree_when_main_busy(self):
        self.mgr.prepare("w1", "p")
        self.mark_busy(self.projects_root / "p")
        res = self.mgr.prepare("w1", "p", worktree="auto")
        wt = self.projects_root / "p-1"
        self.assertTrue(res["worktree"])
        self.assertTrue(res["created"])
        self.assertEqual(res["cwd"], str(wt))
        # A linked worktree carries a .git FILE (same-path metadata).
        self.assertTrue((wt / ".git").is_file())
        # The free p-1 is reused — not piled onto p-2.
        res = self.mgr.prepare("w1", "p", worktree="auto")
        self.assertEqual(res["cwd"], str(wt))
        self.assertFalse(res["created"])
        # Busy worktree + busy main -> the next N is allocated.
        self.mark_busy(wt)
        res = self.mgr.prepare("w1", "p", worktree="auto")
        self.assertEqual(res["cwd"], str(self.projects_root / "p-2"))

    def test_pinned_checkout_must_be_a_verified_worktree(self):
        self.mgr.prepare("w1", "p")
        self.mark_busy(self.projects_root / "p")
        res = self.mgr.prepare("w1", "p", worktree="auto")
        name = Path(res["cwd"]).name
        again = self.mgr.prepare("w1", "p", checkout=name)
        self.assertEqual(again["cwd"], res["cwd"])
        # A stray sibling dir that is not a worktree is refused.
        (self.projects_root / "p-9").mkdir()
        (self.projects_root / "p-9" / ".git").mkdir()
        with self.assertRaises(BlueApiError):
            self.mgr.prepare("w1", "p", checkout="p-9")
        # And a busy pin refuses.
        self.mark_busy(Path(res["cwd"]))
        with self.assertRaises(BlueApiError) as e:
            self.mgr.prepare("w1", "p", checkout=name)
        self.assertEqual(e.exception.detail["code"], "checkout_busy")

    def test_invalid_worktree_mode(self):
        with self.assertRaises(BlueApiError):
            self.mgr.prepare("w1", "p", worktree="weird")


class PublishTest(RepoManagerTestBase):
    def setUp(self):
        super().setUp()
        self.mgr.prepare("w1", "p")
        self.pdir = self.projects_root / "p"
        (self.pdir / "w.txt").write_text("work\n")
        _run(self.pdir, "add", "w.txt")
        _run(self.pdir, "commit", "-m", "agent work")

    def test_publish_namespaced_ref_then_ff_only(self):
        res = self.mgr.publish("w1", "p")
        self.assertEqual(res["target"]["ref"], "w1/main")
        sha = _run(
            self.bare, "rev-parse", "refs/heads/w1/main"
        ).stdout.strip()
        self.assertEqual(sha, res["target"]["sha"])
        self.assertFalse(res["target"]["exists_before"])
        # A second publish with nothing new is still a no-op ff.
        res = self.mgr.publish("w1", "p")
        self.assertTrue(res["target"]["exists_before"])
        # Diverging history refuses: rewind the checkout.
        _run(self.pdir, "reset", "--hard", "HEAD~1")
        with self.assertRaises(BlueApiError) as e:
            self.mgr.publish("w1", "p")
        self.assertEqual(e.exception.detail["code"], "non_fast_forward")

    def test_publish_explicit_refs_and_checkout(self):
        _run(self.pdir, "checkout", "-b", "feat")
        res = self.mgr.publish(
            "w1", "p", ref="feat", target_ref="integration"
        )
        self.assertEqual(res["pushed_ref"], "refs/heads/integration")
        _run(self.bare, "rev-parse", "--verify", "refs/heads/integration")
        # Worktree checkouts publish too.
        self.mark_busy(self.pdir)
        wt = self.mgr.prepare("w1", "p", worktree="auto")
        wdir = Path(wt["cwd"])
        _run(wdir, "checkout", "-b", "wt-branch")
        res = self.mgr.publish("w1", "p", checkout=wdir.name)
        self.assertEqual(res["target"]["ref"], "w1/wt-branch")

    def test_publish_to_default_runs_post_merge_cleanup(self):
        # A publish landing on the store's default leaves the
        # checkout back on the synced default — the pushed branch
        # is dropped locally (the store keeps it namespaced).
        _run(self.pdir, "checkout", "-b", "feat")
        (self.pdir / "f2.txt").write_text("x\n")
        _run(self.pdir, "add", "f2.txt")
        _run(self.pdir, "commit", "-m", "feat")
        res = self.mgr.publish("w1", "p", ref="feat", target_ref="main")
        self.assertEqual(res["post_merge"]["deleted"], ["feat"])
        cur = _run(
            self.pdir, "branch", "--show-current"
        ).stdout.strip()
        self.assertEqual(cur, "main")

    def test_publish_refuses_busy_and_unprovisioned(self):
        self.mark_busy(self.pdir)
        with self.assertRaises(BlueApiError) as e:
            self.mgr.publish("w1", "p")
        self.assertEqual(e.exception.status_code, 409)
        self.assertEqual(e.exception.detail["code"], "checkout_busy")
        # A worktree-shaped dir that git does not know is refused.
        fake = self.projects_root / "p-7"
        (fake / ".git").mkdir(parents=True)
        with self.assertRaises(BlueApiError):
            self.mgr.publish("w1", "p", checkout="p-7")

    def test_publish_ref_validation(self):
        with self.assertRaises(BlueApiError) as e:
            self.mgr.publish("w1", "p", target_ref="bad..name")
        self.assertEqual(
            e.exception.detail["code"], "invalid_target_ref"
        )
        with self.assertRaises(BlueApiError) as e:
            self.mgr.publish("w1", "p", ref="nosuch")
        self.assertEqual(
            e.exception.detail["code"], "missing_source_ref"
        )


class PullTest(RepoManagerTestBase):
    def test_pull_fast_forwards_the_checkout(self):
        self.mgr.prepare("w1", "p")
        pdir = self.projects_root / "p"
        # Advance the 'remote' through a second clone.
        other = self.src_root / "other"
        subprocess.run(
            ["git", "clone", str(self.bare), str(other)],
            check=True, capture_output=True,
        )
        (other / "new.txt").write_text("new\n")
        _run(other, "add", "new.txt")
        _run(other, "commit", "-m", "upstream")
        _run(other, "push", "origin", "main")
        res = self.mgr.prepare("w1", "p", pull=True)
        self.assertEqual(res["pulled"]["branch"], "main")
        self.assertTrue((pdir / "new.txt").exists())


class MergeTest(RepoManagerTestBase):
    """merge — the gitserver-side verb: validation refuses local
    remotes; ssh-backed ones shell `blue-gitserver-merge` out to the
    store host and map the refusal contract onto BlueApiError."""

    SSH_REPO = "ssh://git@gitserver/p.git"

    def _users(self):
        return {
            "w1": {
                "projects_root": str(self.projects_root),
                "projects": {"p": {"repo": self.SSH_REPO}},
            }
        }

    def _ssh_shim(self, script_body: str):
        """Prepend a fake `ssh` to PATH — records its argv in
        $SSH_ARGV_FILE and replies per the test's script body."""
        bindir = self.root / "sshbin"
        bindir.mkdir()
        argv_file = self.root / "ssh-argv.txt"
        shim = bindir / "ssh"
        shim.write_text(
            "#!/bin/sh\n"
            f'echo "$@" > "{argv_file}"\n' + script_body
        )
        shim.chmod(0o755)
        old = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bindir}:{old}"
        self.addCleanup(os.environ.__setitem__, "PATH", old)
        return argv_file

    def test_merge_refuses_a_local_remote(self):
        # self.mgr's project repo is the local bare — merge lives on
        # the gitserver only.
        with self.assertRaises(BlueApiError) as e:
            self.mgr.merge("w1", str(self.bare), "w1/feat")
        self.assertEqual(e.exception.detail["code"], "invalid_remote")
        self.assertEqual(e.exception.status_code, 400)

    def test_merge_parses_the_verb_reply(self):
        argv_file = self._ssh_shim(
            "echo 'merged w1/feat -> main at "
            "aaaa1111bbbb2222cccc3333dddd4444eeee5555'\n"
        )
        out = RepoManager(self._users()).merge(
            "w1", self.SSH_REPO, "w1/feat"
        )
        self.assertEqual(out["state"], "merged")
        self.assertEqual(
            out["sha"], "aaaa1111bbbb2222cccc3333dddd4444eeee5555"
        )
        self.assertEqual(out["repo"], "p.git")
        sent = argv_file.read_text()
        self.assertIn("git@gitserver", sent)
        self.assertIn("blue-gitserver-merge p.git w1/feat", sent)

    def test_merge_forwards_the_target(self):
        argv_file = self._ssh_shim(
            "echo 'already_merged'\n"
        )
        out = RepoManager(self._users()).merge(
            "w1", self.SSH_REPO, "w1/feat", target="release"
        )
        self.assertEqual(out["state"], "already_merged")
        self.assertEqual(out["target"], "release")
        sent = argv_file.read_text()
        self.assertIn(
            "blue-gitserver-merge p.git w1/feat release", sent
        )

    def test_merge_refusal_maps_to_409(self):
        self._ssh_shim(
            "echo 'non_fast_forward w1/feat does not descend "
            "from main'\nexit 3\n"
        )
        with self.assertRaises(BlueApiError) as e:
            RepoManager(self._users()).merge(
                "w1", self.SSH_REPO, "w1/feat"
            )
        self.assertEqual(e.exception.status_code, 409)
        self.assertEqual(
            e.exception.detail["code"], "non_fast_forward"
        )

    def test_merge_transport_failure_is_merge_refused(self):
        self._ssh_shim(
            "echo 'ssh: connect to host gitserver port 22: "
            "Connection refused' >&2\nexit 255\n"
        )
        with self.assertRaises(BlueApiError) as e:
            RepoManager(self._users()).merge(
                "w1", self.SSH_REPO, "w1/feat"
            )
        self.assertEqual(e.exception.status_code, 400)
        self.assertEqual(
            e.exception.detail["code"], "merge_refused"
        )


class ScriptParityTest(RepoManagerTestBase):
    """The module is a thin caller — invoking blue-repo directly with
    the same args produces the same JSON the module returns (the
    manual-run contract: a human can run the exact operation by hand
    and read the same result)."""

    def test_prepare_parity(self):
        via_mgr = self.mgr.prepare("w1", "p")
        # Wipe the clone so the direct call runs the same code path.
        shutil.rmtree(self.projects_root / "p")
        rc, via_script, err = self.script(
            "prepare",
            "--root", str(self.projects_root),
            "--project", "p",
            "--repo", str(self.bare),
            "--agent-user", "w1",
        )
        self.assertEqual(rc, 0, err)
        self.assertIsNotNone(via_script)
        for key in ("cwd", "checkout", "worktree", "created",
                    "branch", "head", "fetched", "pulled"):
            self.assertEqual(via_script[key], via_mgr[key], key)
        self.assertEqual(via_script["agent_user"], "w1")

    def test_error_parity(self):
        rc, _, err = self.script(
            "prepare",
            "--root", str(self.projects_root),
            "--project", "p",
            "--repo", "ssh://git@evil.example/p.git",
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("invalid_remote", err)
        users = {
            "w1": {
                "projects_root": str(self.projects_root),
                "projects": {
                    "p": {"repo": "ssh://git@evil.example/p.git"},
                },
            }
        }
        with self.assertRaises(BlueApiError) as e:
            RepoManager(users).prepare("w1", "p")
        self.assertEqual(
            e.exception.detail["code"], "invalid_remote"
        )


if __name__ == "__main__":
    unittest.main()
