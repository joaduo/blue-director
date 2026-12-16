"""`bsec gitserver` — the shared canonical store's own lifecycle.

Covers the render (bind vs rollback volume + the 0.0.0.0 publish),
the enrollment file ops, remotes.yaml, the append-only hardening
matrix and the guarded merged-branch delete (the one destructive-
shaped op). Docker calls are mocked — the daemon is user-owned on
real installs; git itself runs for real against tmp repos.

Run: uv run python -m unittest tests.test_gitserver -v
"""

import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest import mock

from bsec import docker, gitserver
from bsec.users import BsecError

ROOT = Path(__file__).resolve().parents[1]


def _proc(rc=0, out="", err=""):
    return CompletedProcess([], rc, stdout=out, stderr=err)


def _git(*args, cwd=None):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True,
        check=True,
    )


class ProbeTest(unittest.TestCase):
    """The reachability contract — keeper port + ssh banner, never
    docker inspect. Three states: unresolved / closed / ok."""

    def _conn(self, banner):
        class _C:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def settimeout(self, _t):
                pass

            def recv(self, _n):
                return banner

        return _C()

    def test_unresolved_when_the_role_has_no_port(self):
        with mock.patch.object(
            gitserver, "_resolve_keeper_port",
            return_value=(
                None,
                "no registration for "
                "blue-secretary/shared/blue-gitserver",
            ),
        ):
            self.assertEqual(
                gitserver.probe(),
                (
                    "unresolved",
                    None,
                    "no registration for "
                    "blue-secretary/shared/blue-gitserver",
                ),
            )
            self.assertFalse(gitserver.reachable())

    def test_unresolved_detail_when_the_keeper_is_down(self):
        with mock.patch.object(
            gitserver, "_resolve_keeper_port",
            return_value=(
                None,
                "port-keeper unreachable on 127.0.0.1:3000; "
                "pkeeper not found",
            ),
        ):
            self.assertEqual(
                gitserver.probe(),
                (
                    "unresolved",
                    None,
                    "port-keeper unreachable on 127.0.0.1:3000; "
                    "pkeeper not found",
                ),
            )

    def test_closed_when_nothing_answers(self):
        with mock.patch.object(
            gitserver, "_resolve_keeper_port", return_value=(8901, None)
        ), mock.patch.object(
            gitserver.socket, "create_connection", side_effect=OSError
        ):
            self.assertEqual(gitserver.probe(), ("closed", 8901, None))

    def test_closed_when_a_non_ssh_listener_holds_the_port(self):
        with mock.patch.object(
            gitserver, "_resolve_keeper_port", return_value=(8901, None)
        ), mock.patch.object(
            gitserver.socket, "create_connection",
            return_value=self._conn(b"HTTP/1.1 200\r\n"),
        ):
            self.assertEqual(gitserver.probe(), ("closed", 8901, None))

    def test_ok_on_an_ssh_banner(self):
        with mock.patch.object(
            gitserver, "_resolve_keeper_port", return_value=(8901, None)
        ), mock.patch.object(
            gitserver.socket, "create_connection",
            return_value=self._conn(b"SSH-2.0-OpenSSH_9.6\r\n"),
        ):
            self.assertEqual(gitserver.probe(), ("ok", 8901, None))
            self.assertTrue(gitserver.reachable())


class SharedRenderTest(unittest.TestCase):
    def test_bind_mode_is_the_default(self):
        doc = gitserver.render_shared_compose()
        svc = doc["services"]["gitserver"]
        self.assertEqual(
            svc["ports"], ["0.0.0.0:${GITSERVER_PORT}:22"]
        )
        self.assertIn("${GITSERVER_STORE}:/srv/git", svc["volumes"])
        self.assertNotIn("volumes", doc)

    def test_volume_mode_keeps_the_legacy_volume(self):
        doc = gitserver.render_shared_compose(volume_mode=True)
        self.assertEqual(
            doc["services"]["gitserver"]["volumes"][0], "repos:/srv/git"
        )
        self.assertEqual(
            doc["volumes"]["repos"], {"name": docker.GIT_VOLUME}
        )


class UpFlowTest(unittest.TestCase):
    """`gitserver up` — image build skip, store migration probe,
    enrollment, shared compose render + reconcile."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _run(self, volume=False, image="img", volume_inspect_rc=1):
        projects = {}

        def fake_write(dir_, doc, dotenv):
            projects[dir_] = (doc, dotenv)
            return dir_ / "compose.yaml", dir_ / ".env"

        pub = self.root / "key.pub"
        pub.write_text("ssh-ed25519 S0VZ k\n", encoding="utf-8")

        def fake_docker(*args, check=True):
            # `volume inspect` — the legacy volume is absent.
            return _proc(volume_inspect_rc)

        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(docker, "_docker_dir", return_value=self.root))
            enter(mock.patch.object(docker, "_require_docker"))
            enter(mock.patch.object(docker, "_image_id", return_value=image))
            enter(mock.patch.object(docker, "_docker", side_effect=fake_docker))
            enter(mock.patch.object(
                docker, "_keypair",
                return_value=(self.root / "key", pub),
            ))
            enter(mock.patch.object(
                docker, "_reserve_port", return_value=8901
            ))
            build = enter(mock.patch.object(gitserver, "sh"))
            compose = enter(mock.patch.object(docker, "_compose"))
            write = enter(mock.patch.object(
                docker, "_write_project", side_effect=fake_write
            ))
            enter(mock.patch.dict(os.environ, {"HOME": str(self.root)}))
            gitserver.cmd_up(volume=volume)
            return projects, build, compose, write

    def test_up_renders_bind_store_and_publishes_everywhere(self):
        projects, build, compose, write = self._run()
        # Image already present — no build.
        build.assert_not_called()
        compose.assert_called_once()
        self.assertEqual(compose.call_args.args[0], docker.SHARED_PROJECT)
        doc, dotenv = projects[self.root / "shared"]
        svc = doc["services"]["gitserver"]
        self.assertEqual(svc["ports"], ["0.0.0.0:${GITSERVER_PORT}:22"])
        self.assertIn("${GITSERVER_STORE}:/srv/git", svc["volumes"])
        self.assertEqual(dotenv["GITSERVER_STORE"], self.root / "gitserver" / "repos")
        self.assertEqual(
            dotenv["AUTHORIZED_KEYS"],
            self.root / "gitserver" / "authorized_keys",
        )
        # The env keypair got enrolled (the mount reads it).
        keys = (self.root / "gitserver" / "authorized_keys").read_text()
        self.assertIn("ssh-ed25519 S0VZ k", keys)

    def test_up_builds_a_missing_image(self):
        projects, build, compose, write = self._run(image="")
        build.assert_called_once()
        argv = build.call_args.args[0]
        self.assertEqual(argv[:3], ["docker", "build", "-t"])

    def test_volume_mode_keeps_named_volume(self):
        projects, build, compose, write = self._run(volume=True)
        doc, dotenv = projects[self.root / "shared"]
        self.assertIn("repos:/srv/git", doc["services"]["gitserver"]["volumes"])
        self.assertNotIn("GITSERVER_STORE", dotenv)

    def test_legacy_volume_exports_into_an_empty_store(self):
        volume_calls = []

        def fake_docker(*args, check=True):
            volume_calls.append(args)
            if args[:2] == ("volume", "inspect"):
                return _proc(0)  # the legacy volume exists
            return _proc(0)

        pub = self.root / "key.pub"
        pub.write_text("ssh-ed25519 S0VZ k\n", encoding="utf-8")
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(docker, "_docker_dir", return_value=self.root))
            enter(mock.patch.object(docker, "_require_docker"))
            enter(mock.patch.object(docker, "_image_id", return_value="img"))
            enter(mock.patch.object(docker, "_docker", side_effect=fake_docker))
            enter(mock.patch.object(
                docker, "_keypair",
                return_value=(self.root / "key", pub),
            ))
            enter(mock.patch.object(docker, "_reserve_port", return_value=8901))
            enter(mock.patch.object(gitserver, "sh"))
            enter(mock.patch.object(docker, "_compose"))
            enter(mock.patch.object(
                docker, "_write_project",
                side_effect=lambda d, doc, e: (d / "c.yaml", d / ".env"),
            ))
            enter(mock.patch.dict(os.environ, {"HOME": str(self.root)}))
            gitserver.cmd_up()
        run_calls = [c for c in volume_calls if c[0] == "run"]
        self.assertEqual(len(run_calls), 1)
        argv = run_calls[0]
        self.assertIn(f"{docker.GIT_VOLUME}:/from:ro", argv)
        self.assertIn(
            str(self.root / "gitserver" / "repos") + ":/to", argv
        )

    def test_compose_shared_renders_and_ups_the_gitserver_only(self):
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(docker, "_docker_dir", return_value=self.root))
            enter(mock.patch.object(docker, "_docker", return_value=_proc(0)))
            write = enter(mock.patch.object(
                docker, "_write_project",
                return_value=(self.root / "c.yaml", self.root / "e.env"),
            ))
            compose = enter(mock.patch.object(docker, "_compose"))
            gitserver._compose_shared(False, 8901)
        compose.assert_called_once()
        doc, dotenv = write.call_args.args[1], write.call_args.args[2]
        self.assertEqual(set(doc["services"]), {"gitserver"})
        self.assertNotIn("networks", doc["services"]["gitserver"])
        self.assertNotIn("networks", doc)
        self.assertEqual(dotenv["GITSERVER_PORT"], 8901)


class DownTest(unittest.TestCase):
    def test_down_compose_downs_the_shared_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shared = root / "shared"
            shared.mkdir()
            (shared / "compose.yaml").write_text("services: {}\n")
            with contextlib.ExitStack() as stack:
                enter = stack.enter_context
                enter(mock.patch.object(docker, "_docker_dir", return_value=root))
                enter(mock.patch.object(docker, "_require_docker"))
                enter(mock.patch.object(docker, "_container_exists", return_value=False))
                compose = enter(mock.patch.object(docker, "_compose"))
                gitserver.cmd_down()
            compose.assert_called_once()
            self.assertEqual(compose.call_args.args[0], docker.SHARED_PROJECT)
            self.assertIn("down", compose.call_args.args)


class RemotesTest(unittest.TestCase):
    def test_remote_set_list_delete_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with contextlib.ExitStack() as stack:
                enter = stack.enter_context
                enter(mock.patch.object(docker, "_docker_dir", return_value=root))
                gitserver.cmd_remote("app", "git@github.com:org/app.git")
                self.assertEqual(
                    gitserver._load_remotes(),
                    {"app": "git@github.com:org/app.git"},
                )
                gitserver.cmd_remote("app", delete=True)
                self.assertEqual(gitserver._load_remotes(), {})
            self.assertTrue(
                (root / "gitserver" / "remotes.yaml").is_file()
            )

    def test_mirror_pushes_heads_and_tags_with_prune(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "gitserver" / "repos"
            repo = store / "app.git"
            repo.mkdir(parents=True)
            pushed = []

            def fake_sh(argv, **kw):
                pushed.append((argv, kw))
                return _proc(0)

            with contextlib.ExitStack() as stack:
                enter = stack.enter_context
                enter(mock.patch.object(docker, "_docker_dir", return_value=root))
                enter(mock.patch.object(docker, "_gitserver_port", return_value=8901))
                enter(mock.patch.object(gitserver, "sh", side_effect=fake_sh))
                enter(mock.patch.object(
                    gitserver, "_load_remotes",
                    return_value={"app": "git@github.com:org/app.git"},
                ))
                enter(mock.patch.object(
                    gitserver, "_load_agent_config", return_value={}
                ))
                gitserver.cmd_mirror()
            argv = pushed[0][0]
            # The bind-mounted store pushes directly — no temp clone.
            self.assertEqual(argv[2], str(repo))
            self.assertIn("--prune", argv)
            self.assertIn("refs/heads/*:refs/heads/*", argv)
            self.assertIn("refs/tags/*:refs/tags/*", argv)


class DeleteMergedTest(unittest.TestCase):
    """The guarded delete — real git repos in a tmp store."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        # A work repo on `main` with two branches: `merged` (a main
        # descendant) and `side` (diverged — NOT merged).
        work = self.root / "work"
        work.mkdir()
        _git("init", "-b", "main", cwd=work)
        _git("config", "user.email", "t@t", cwd=work)
        _git("config", "user.name", "t", cwd=work)
        (work / "f").write_text("one\n")
        _git("add", "f", cwd=work)
        _git("commit", "-m", "one", cwd=work)
        _git("checkout", "-b", "merged", cwd=work)
        (work / "f").write_text("two\n")
        _git("commit", "-am", "two", cwd=work)
        _git("checkout", "main", cwd=work)
        _git("merge", "--ff", "merged", cwd=work)
        _git("checkout", "-b", "side", "HEAD~1", cwd=work)
        (work / "g").write_text("side\n")
        _git("add", "g", cwd=work)
        _git("commit", "-m", "side", cwd=work)
        _git("checkout", "main", cwd=work)
        # Bare clone = the store repo.
        store = self.root / "store"
        store.mkdir()
        _git("clone", "--bare", str(work), str(store / "app.git"))
        self.repo = store / "app.git"

    def test_merged_branch_deletes(self):
        result = gitserver.delete_merged_local(self.repo, "merged")
        self.assertEqual(result["deleted"], "merged")
        self.assertEqual(result["default"], "main")
        proc = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "--verify",
             "--quiet", "refs/heads/merged"],
            capture_output=True,
        )
        self.assertNotEqual(proc.returncode, 0)

    def test_unmerged_branch_is_refused(self):
        with self.assertRaisesRegex(BsecError, "not merged"):
            gitserver.delete_merged_local(self.repo, "side")

    def test_default_branch_is_refused(self):
        with self.assertRaisesRegex(BsecError, "default branch"):
            gitserver.delete_merged_local(self.repo, "main")

    def test_missing_branch_is_refused(self):
        with self.assertRaisesRegex(BsecError, "no such branch"):
            gitserver.delete_merged_local(self.repo, "absent")

    def test_bad_branch_name_is_refused(self):
        with self.assertRaisesRegex(BsecError, "invalid branch"):
            gitserver.delete_merged_local(self.repo, "..")

    def test_url_routes_to_the_ssh_verb(self):
        captured = []

        def fake_sh(argv, **kw):
            captured.append(argv)
            return _proc(0, "deleted merged (merged into main) in app.git")

        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(
                docker, "_keypair",
                return_value=(self.root / "k", self.root / "k.pub"),
            ))
            enter(mock.patch.object(docker, "_gitserver_port", return_value=8901))
            enter(mock.patch.dict(os.environ, {}, clear=False))
            os.environ.pop("BLUEDIRECTOR_DOCKER", None)
            enter(mock.patch.object(gitserver, "sh", side_effect=fake_sh))
            result = gitserver.delete_merged_branch(
                "ssh://git@gitserver/app.git", "merged"
            )
        argv = captured[0]
        self.assertEqual(argv[0], "ssh")
        self.assertIn("git@127.0.0.1", argv)
        self.assertIn("8901", argv)
        self.assertEqual(
            argv[-1],
            "blue-gitserver-delete-merged app.git merged",
        )
        self.assertEqual(result["deleted"], "merged")

    def test_ssh_refusal_surfaces_the_server_reason(self):
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(
                docker, "_keypair",
                return_value=(self.root / "k", self.root / "k.pub"),
            ))
            enter(mock.patch.object(docker, "_gitserver_port", return_value=8901))
            os.environ.pop("BLUEDIRECTOR_DOCKER", None)
            enter(mock.patch.object(
                gitserver, "sh",
                return_value=_proc(1, "", "git-serve: side is not merged"),
            ))
            with self.assertRaisesRegex(BsecError, "not merged"):
                gitserver.delete_merged_branch(
                    "ssh://git@gitserver/app.git", "side"
                )

    def test_local_path_routes_to_the_local_guard(self):
        result = gitserver.delete_merged_branch(
            str(self.repo), "merged"
        )
        self.assertEqual(result["via"], "local")

    def test_cli_delete_branch_uses_the_bind_store(self):
        store = self.root / "gitserver" / "repos"
        store.mkdir(parents=True)
        _git("clone", "--bare", str(self.repo), str(store / "app.git"))
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(docker, "_docker_dir", return_value=self.root))
            enter(mock.patch.object(gitserver, "store_mode", return_value="bind"))
            gitserver.cmd_delete_branch("app", "merged")
        proc = subprocess.run(
            ["git", "-C", str(store / "app.git"), "rev-parse",
             "--verify", "--quiet", "refs/heads/merged"],
            capture_output=True,
        )
        self.assertNotEqual(proc.returncode, 0)

    def test_cli_delete_branch_volume_mode_execs_the_verb(self):
        execs = []

        def fake_docker(*args, check=True):
            execs.append(args)
            return _proc(0)

        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(docker, "_docker_dir", return_value=self.root))
            enter(mock.patch.object(gitserver, "store_mode", return_value="volume"))
            enter(mock.patch.object(docker, "_container_running", return_value=True))
            enter(mock.patch.object(docker, "_docker", side_effect=fake_docker))
            gitserver.cmd_delete_branch("app", "merged")
        self.assertEqual(
            execs[0],
            ("exec", "-u", "git", docker.GITSERVER,
             "blue-gitserver-delete-merged", "app.git", "merged"),
        )


class HardenTest(unittest.TestCase):
    def test_harden_store_sets_the_deny_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            repo = store / "app.git"
            _git("init", "--bare", str(repo))
            repos = gitserver.harden_store(store)
            self.assertEqual(repos, [repo])
            for key, want in gitserver.STORE_DENY_CONFIG.items():
                out = subprocess.run(
                    ["git", "-C", str(repo), "config", "--get", key],
                    capture_output=True, text=True,
                )
                self.assertEqual(out.stdout.strip(), want)


class DoctorTest(unittest.TestCase):
    def test_missing_flags_report_then_fix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "gitserver" / "repos"
            repo = store / "app.git"
            repo.mkdir(parents=True)
            _git("init", "--bare", str(repo))
            (root / "gitserver" / "authorized_keys").write_text(
                'command="/usr/local/bin/git-serve" ssh-ed25519 S0VZ k\n'
            )
            with contextlib.ExitStack() as stack:
                enter = stack.enter_context
                enter(mock.patch.object(docker, "_docker_dir", return_value=root))
                enter(mock.patch.object(docker, "_require_docker"))
                enter(mock.patch.object(docker, "_image_id", return_value="img"))
                enter(mock.patch.object(docker, "_container_running", return_value=True))
                enter(mock.patch.object(
                    gitserver, "probe", return_value=("ok", 8901, None)
                ))
                with self.assertRaisesRegex(BsecError, "issue"):
                    gitserver.cmd_doctor()
                gitserver.cmd_doctor(fix=True)
                for key, want in gitserver.STORE_DENY_CONFIG.items():
                    out = subprocess.run(
                        ["git", "-C", str(repo), "config", "--get", key],
                        capture_output=True, text=True,
                    )
                    self.assertEqual(out.stdout.strip(), want)


class SafeDirectoryTest(unittest.TestCase):
    """The git user's global config must carry ``safe.directory`` —
    a bind-mounted store arrives foreign-owned inside the container
    (root:root through virtiofs), so without it git's
    dubious-ownership guard refuses every git-user repo op (seed
    execs, ssh pushes) as ``fatal: not in a git directory``. Repo
    config can't hold the key (ignored by design), and git's HOME is
    /srv/git — its global config is /srv/git/.gitconfig, re-asserted
    by the entrypoint every boot so a remount can't lose it."""

    def test_entrypoint_writes_safe_directory_in_gits_global_config(self):
        entry = (
            ROOT / "docker" / "gitserver" / "entrypoint.sh"
        ).read_text(encoding="utf-8")
        self.assertIn("/srv/git/.gitconfig", entry)
        self.assertIn("safe.directory", entry)

    def test_gitconfig_setting_defeats_the_guard(self):
        # The mechanism end-to-end: a global config carrying
        # safe.directory '*' is what unblocks ops on a foreign-owned
        # repo. Ownership skew can't be faked without another uid,
        # but git honors GIT_CONFIG_GLOBAL — prove the written file
        # parses and carries the key the guard consults.
        with tempfile.TemporaryDirectory() as tmp:
            gitcfg = Path(tmp) / ".gitconfig"
            subprocess.run(
                ["git", "config", "--file", str(gitcfg),
                 "--add", "safe.directory", "*"],
                check=True, capture_output=True,
            )
            out = subprocess.run(
                ["git", "config", "--file", str(gitcfg),
                 "--get-all", "safe.directory"],
                check=True, capture_output=True, text=True,
            )
            self.assertEqual(out.stdout.strip(), "*")


class GitServeScriptTest(unittest.TestCase):
    """The forced command's dispatch — runs the real script with a
    stubbed SSH_ORIGINAL_COMMAND (exec paths never reach git-shell
    on refusal)."""

    def _serve(self, command, args=()):
        script = ROOT / "docker" / "gitserver" / "git-serve"
        return subprocess.run(
            ["sh", str(script), *args],
            env={"SSH_ORIGINAL_COMMAND": command, "PATH": "/usr/bin:/bin"},
            capture_output=True, text=True,
        )

    def test_forbidden_command_is_refused(self):
        proc = self._serve("rm -rf /")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("forbidden command", proc.stderr)

    def test_read_only_key_cannot_push(self):
        proc = self._serve("git-receive-pack 'app.git'", ("--read-only",))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("read-only", proc.stderr)

    def test_read_only_key_cannot_delete_merged(self):
        proc = self._serve(
            "blue-gitserver-delete-merged app.git feat",
            ("--read-only",),
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("read-only", proc.stderr)

    def test_delete_merged_rejects_path_escape(self):
        proc = self._serve("blue-gitserver-delete-merged ../x.git feat")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("path escape", proc.stderr)

    def test_delete_merged_rejects_wrong_arity(self):
        proc = self._serve("blue-gitserver-delete-merged app.git")
        self.assertEqual(proc.returncode, 1)

    def test_read_only_key_cannot_init(self):
        proc = self._serve(
            "blue-gitserver-init app.git main",
            ("--read-only",),
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("read-only", proc.stderr)

    def test_init_rejects_path_escape(self):
        proc = self._serve("blue-gitserver-init ../x.git main")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("path escape", proc.stderr)

    def test_init_rejects_wrong_arity(self):
        proc = self._serve("blue-gitserver-init app.git")
        self.assertEqual(proc.returncode, 1)

    def test_read_only_key_cannot_tag(self):
        proc = self._serve(
            "blue-gitserver-tag app.git session/s1 HEAD",
            ("--read-only",),
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("read-only", proc.stderr)

    def test_tag_rejects_path_escape(self):
        proc = self._serve(
            "blue-gitserver-tag ../x.git session/s1 HEAD"
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("path escape", proc.stderr)

    def test_tag_rejects_wrong_arity(self):
        proc = self._serve("blue-gitserver-tag app.git session/s1")
        self.assertEqual(proc.returncode, 1)

    def test_read_only_key_cannot_merge(self):
        proc = self._serve(
            "blue-gitserver-merge app.git w1/feat",
            ("--read-only",),
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("read-only", proc.stderr)

    def test_merge_rejects_path_escape(self):
        proc = self._serve("blue-gitserver-merge ../x.git w1/feat")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("path escape", proc.stderr)

    def test_merge_rejects_wrong_arity(self):
        proc = self._serve("blue-gitserver-merge app.git")
        self.assertEqual(proc.returncode, 1)
        proc = self._serve(
            "blue-gitserver-merge app.git a b c"
        )
        self.assertEqual(proc.returncode, 1)


class GitserverTagScriptTest(unittest.TestCase):
    """The tag verb's in-container body — the real script + real git
    against a throwaway store root (BLUE_GITSERVER_STORE override)."""

    def _tag(self, *args, store):
        script = ROOT / "docker" / "gitserver" / "blue-gitserver-tag"
        env = dict(os.environ)
        env["BLUE_GITSERVER_STORE"] = str(store)
        return subprocess.run(
            ["sh", str(script), *args],
            env=env, capture_output=True, text=True,
        )

    def _store_repo(self, store):
        """`app.git` in the store with one commit — returns its sha."""
        work = store / "work"
        work.mkdir()
        _git("init", "-b", "main", cwd=work)
        _git("config", "user.email", "t@t", cwd=work)
        _git("config", "user.name", "t", cwd=work)
        (work / "f").write_text("x\n")
        _git("add", "f", cwd=work)
        _git("commit", "-m", "c1", cwd=work)
        _git("clone", "--bare", str(work), str(store / "app.git"))
        return _git(
            "-C", str(work), "rev-parse", "HEAD"
        ).stdout.strip()

    def test_creates_an_annotated_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            sha = self._store_repo(store)
            proc = self._tag(
                "app.git", "session/s1", sha, "msg one",
                store=store,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(
                proc.stdout.startswith(f"tagged session/s1 {sha}")
            )
            kind = _git(
                "-C", str(store / "app.git"), "for-each-ref",
                "--format=%(objecttype)",
                "refs/tags/session/s1",
            ).stdout.strip()
            self.assertEqual(kind, "tag")  # annotated
            peeled = _git(
                "-C", str(store / "app.git"), "rev-parse",
                "session/s1^{commit}",
            ).stdout.strip()
            self.assertEqual(peeled, sha)

    def test_same_target_rerun_reports_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            sha = self._store_repo(store)
            self._tag("app.git", "session/s1", sha, store=store)
            proc = self._tag(
                "app.git", "session/s1", sha, store=store
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(proc.stdout.startswith("exists session/s1"))

    def test_conflicting_tag_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            sha = self._store_repo(store)
            work = store / "work"
            (work / "f").write_text("y\n")
            _git("-C", str(work), "commit", "-am", "c2")
            sha2 = _git(
                "-C", str(work), "rev-parse", "HEAD"
            ).stdout.strip()
            _git(
                "-C", str(work), "push",
                str(store / "app.git"), "main",
            )
            self._tag("app.git", "session/s1", sha, store=store)
            proc = self._tag(
                "app.git", "session/s1", sha2, store=store
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("immutable", proc.stderr)

    def test_non_session_names_and_bad_targets_refuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            sha = self._store_repo(store)
            proc = self._tag("app.git", "v1", sha, store=store)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("session/<id>", proc.stderr)
            proc = self._tag(
                "app.git", "session/x", "definitely-not-a-ref",
                store=store,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("not a commit", proc.stderr)
            proc = self._tag("gone.git", "session/x", sha, store=store)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("no such repo", proc.stderr)


class GitserverInitScriptTest(unittest.TestCase):
    """The init verb's in-container body — the real script against a
    throwaway store root (BLUE_GITSERVER_STORE override), git runs
    for real."""

    def _init(self, *args, store=None):
        script = ROOT / "docker" / "gitserver" / "blue-gitserver-init"
        env = dict(os.environ)
        if store is not None:
            env["BLUE_GITSERVER_STORE"] = str(store)
        return subprocess.run(
            ["sh", str(script), *args],
            env=env, capture_output=True, text=True,
        )

    def test_creates_bare_repo_with_deny_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            proc = self._init("app.git", "main", store=store)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(proc.stdout.startswith("created "))
            repo = store / "app.git"
            self.assertTrue(repo.is_dir())
            cfg = _git("-C", str(repo), "config", "--list").stdout
            self.assertIn("receive.denynonfastforwards=true", cfg)
            self.assertIn("receive.denydeletes=true", cfg)
            head = _git(
                "-C", str(repo), "symbolic-ref", "--short", "HEAD"
            ).stdout
            self.assertEqual(head.strip(), "main")

    def test_existing_repo_reports_exists_and_rehardens(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            first = self._init("app.git", "main", store=store)
            self.assertTrue(first.stdout.startswith("created"))
            _git("-C", str(store / "app.git"), "config",
                 "receive.denyDeletes", "false")
            proc = self._init("app.git", "main", store=store)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(proc.stdout.startswith("exists "))
            cfg = _git("-C", str(store / "app.git"),
                       "config", "--list").stdout
            self.assertIn("receive.denydeletes=true", cfg)

    def test_bad_repo_names_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ("../x.git", "a/b.git", "no-suffix", "we$ird.git"):
                proc = self._init(bad, "main", store=Path(tmp))
                self.assertEqual(proc.returncode, 1, bad)
                self.assertIn("git-serve:", proc.stderr, bad)

    def test_bad_branch_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._init("app.git", "bad..branch", store=Path(tmp))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("bad branch", proc.stderr)


class GitserverMergeScriptTest(unittest.TestCase):
    """The merge verb's in-container body — the real script + real
    git against a throwaway store root (BLUE_GITSERVER_STORE
    override). Fast-forward-only ref moves: ``merged`` /
    ``already_merged`` (rc 0), ``non_fast_forward`` (rc 3),
    ``target_moved`` (rc 5, after one CAS retry), missing refs and
    bad names refused."""

    def _merge(self, *args, store, env_extra=None):
        script = ROOT / "docker" / "gitserver" / "blue-gitserver-merge"
        env = dict(os.environ)
        env["BLUE_GITSERVER_STORE"] = str(store)
        env.update(env_extra or {})
        return subprocess.run(
            ["sh", str(script), *args],
            env=env, capture_output=True, text=True,
        )

    def _store_repo(self, store):
        """`app.git` in the store: main at c1, ``w1/feat`` one commit
        ahead, ``w1/div`` diverged. Returns the work repo."""
        work = store / "work"
        work.mkdir()
        _git("init", "-b", "main", cwd=work)
        _git("config", "user.email", "t@t", cwd=work)
        _git("config", "user.name", "t", cwd=work)
        (work / "f").write_text("x\n")
        _git("add", "f", cwd=work)
        _git("commit", "-m", "c1", cwd=work)
        _git("clone", "--bare", str(work), str(store / "app.git"))
        _git("checkout", "-b", "feat", cwd=work)
        (work / "g").write_text("work\n")
        _git("add", "g", cwd=work)
        _git("commit", "-m", "c2", cwd=work)
        _git(
            "push", str(store / "app.git"),
            "feat:refs/heads/w1/feat", cwd=work,
        )
        _git("checkout", "-b", "div", "main", cwd=work)
        (work / "d").write_text("div\n")
        _git("add", "d", cwd=work)
        _git("commit", "-m", "d1", cwd=work)
        _git(
            "push", str(store / "app.git"),
            "div:refs/heads/w1/div", cwd=work,
        )
        # Diverge the store's main from w1/div: main gains a commit
        # div lacks.
        _git("checkout", "main", cwd=work)
        (work / "m").write_text("m\n")
        _git("add", "m", cwd=work)
        _git("commit", "-m", "m1", cwd=work)
        _git("push", str(store / "app.git"), "main", cwd=work)
        return work

    def test_ff_merge_moves_the_default_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            self._store_repo(store)
            repo = store / "app.git"
            # Rewind the store's main so w1/feat is strictly ahead.
            base = _git(
                "-C", str(repo), "rev-parse", "refs/heads/w1/feat^"
            ).stdout.strip()
            _git("-C", str(repo), "update-ref", "refs/heads/main", base)
            feat = _git(
                "-C", str(repo), "rev-parse", "refs/heads/w1/feat"
            ).stdout.strip()
            proc = self._merge("app.git", "w1/feat", store=store)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(
                proc.stdout.startswith("merged w1/feat -> main at"),
                proc.stdout,
            )
            landed = _git(
                "-C", str(repo), "rev-parse", "refs/heads/main"
            ).stdout.strip()
            self.assertEqual(landed, feat)

    def test_already_merged_is_an_idempotent_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            self._store_repo(store)
            repo = store / "app.git"
            # A branch whose tip the target already contains —
            # w1/base sits at main's parent.
            _git(
                "-C", str(repo), "update-ref", "refs/heads/w1/base",
                "refs/heads/main^",
            )
            proc = self._merge("app.git", "w1/base", store=store)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(
                proc.stdout.startswith("already_merged"), proc.stdout
            )

    def test_non_fast_forward_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            self._store_repo(store)
            proc = self._merge("app.git", "w1/div", store=store)
            self.assertEqual(proc.returncode, 3)
            self.assertTrue(
                proc.stdout.startswith("non_fast_forward"),
                proc.stdout,
            )

    def test_explicit_target_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            self._store_repo(store)
            repo = store / "app.git"
            _git("-C", str(repo), "branch", "release", "refs/heads/main~1")
            # w1/feat descends from main~1? No — feat is one ahead of
            # c1 and main~1 is c2's parent... make release = feat's
            # parent so the merge is a pure ff.
            _git(
                "-C", str(repo), "update-ref", "refs/heads/release",
                "refs/heads/w1/feat^",
            )
            proc = self._merge(
                "app.git", "w1/feat", "release", store=store
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("-> release at", proc.stdout)

    def test_branch_equal_target_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            self._store_repo(store)
            proc = self._merge("app.git", "main", store=store)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("branch equals target", proc.stderr)

    def test_missing_refs_refuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            self._store_repo(store)
            proc = self._merge("app.git", "w1/ghost", store=store)
            self.assertEqual(proc.returncode, 4)
            self.assertIn("no such branch", proc.stderr)
            proc = self._merge(
                "app.git", "w1/feat", "ghost", store=store
            )
            self.assertEqual(proc.returncode, 4)
            self.assertIn("no such ref", proc.stderr)

    def test_bad_names_refuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            self._store_repo(store)
            for bad in ("../x.git", "a/b.git", "no-suffix"):
                proc = self._merge(bad, "w1/feat", store=store)
                self.assertEqual(proc.returncode, 1, bad)
                self.assertIn("git-serve:", proc.stderr, bad)
            proc = self._merge("app.git", "bad..ref", store=store)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("bad branch", proc.stderr)
            proc = self._merge(
                "app.git", "w1/feat", "bad..target", store=store
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("bad target", proc.stderr)
            proc = self._merge("gone.git", "w1/feat", store=store)
            self.assertEqual(proc.returncode, 4)
            self.assertIn("no such repo", proc.stderr)

    def _git_shim(self, store, fails):
        """A PATH-leading git that refuses the first ``fails``
        update-ref calls — a simulated concurrent writer beating the
        CAS (the retry then re-verifies)."""
        bindir = store / "shimbin"
        bindir.mkdir()
        state = store / "shimstate"
        real = shutil.which("git")
        shim = bindir / "git"
        shim.write_text(
            "#!/bin/sh\n"
            'if [ "$3" = "update-ref" ]; then\n'
            f'    f="{state}/fails"\n'
            '    mkdir -p "$(dirname "$f")"\n'
            '    n=0; [ -f "$f" ] && n=$(cat "$f")\n'
            '    n=$((n + 1)); echo "$n" > "$f"\n'
            f'    if [ "$n" -le "{fails}" ]; then exit 1; fi\n'
            "fi\n"
            f'exec "{real}" "$@"\n'
        )
        shim.chmod(0o755)
        return bindir

    def test_cas_retry_recovers_a_moved_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            self._store_repo(store)
            repo = store / "app.git"
            _git(
                "-C", str(repo), "update-ref", "refs/heads/main",
                "refs/heads/w1/feat^",
            )
            bindir = self._git_shim(store, fails=1)
            proc = self._merge(
                "app.git", "w1/feat", store=store,
                env_extra={
                    "PATH": f"{bindir}:{os.environ['PATH']}",
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(
                proc.stdout.startswith("merged"), proc.stdout
            )

    def test_cas_double_loss_reports_target_moved(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            self._store_repo(store)
            repo = store / "app.git"
            _git(
                "-C", str(repo), "update-ref", "refs/heads/main",
                "refs/heads/w1/feat^",
            )
            bindir = self._git_shim(store, fails=2)
            proc = self._merge(
                "app.git", "w1/feat", store=store,
                env_extra={
                    "PATH": f"{bindir}:{os.environ['PATH']}",
                },
            )
            self.assertEqual(proc.returncode, 5)
            self.assertTrue(
                proc.stdout.startswith("target_moved"), proc.stdout
            )


class WireHelpersTest(unittest.TestCase):
    """The ssh wire helpers — key/host resolution is the same shared
    target the delete-merged verb uses (container: seeded key + alias;
    host: enrolled keypair + published port)."""

    def _env(self, docker_mode):
        return mock.patch.dict(
            os.environ,
            {"BLUEDIRECTOR_DOCKER": "1"} if docker_mode else {},
            clear=False,
        )

    def test_init_verb_runs_over_ssh(self):
        captured = []

        def fake_sh(argv, **kw):
            captured.append(argv)
            return _proc(0, "created /srv/git/app.git")

        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(
                docker, "_keypair",
                return_value=(Path("/k"), Path("/k.pub")),
            ))
            enter(mock.patch.object(
                docker, "_gitserver_port", return_value=8901
            ))
            os.environ.pop("BLUEDIRECTOR_DOCKER", None)
            enter(mock.patch.object(
                gitserver, "sh", side_effect=fake_sh
            ))
            self.assertEqual(
                gitserver.init_store_repo("app", "main"), "created"
            )
        argv = captured[0]
        self.assertEqual(argv[0], "ssh")
        self.assertIn("git@127.0.0.1", argv)
        self.assertEqual(
            argv[-1], "blue-gitserver-init app.git main"
        )

    def test_init_refusal_surfaces_the_server_reason(self):
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(
                docker, "_keypair",
                return_value=(Path("/k"), Path("/k.pub")),
            ))
            enter(mock.patch.object(
                docker, "_gitserver_port", return_value=8901
            ))
            os.environ.pop("BLUEDIRECTOR_DOCKER", None)
            enter(mock.patch.object(
                gitserver, "sh",
                return_value=_proc(1, "", "git-serve: bad repo name"),
            ))
            with self.assertRaisesRegex(BsecError, "bad repo name"):
                gitserver.init_store_repo("app", "main")

    def test_merge_verb_runs_over_ssh(self):
        captured = []

        def fake_sh(argv, **kw):
            captured.append(argv)
            return _proc(0, f"merged w1/feat -> main at {'a' * 40}")

        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(
                docker, "_keypair",
                return_value=(Path("/k"), Path("/k.pub")),
            ))
            enter(mock.patch.object(
                docker, "_gitserver_port", return_value=8901
            ))
            os.environ.pop("BLUEDIRECTOR_DOCKER", None)
            enter(mock.patch.object(
                gitserver, "sh", side_effect=fake_sh
            ))
            result = gitserver.merge_branch(
                "ssh://git@gitserver/app.git", "w1/feat"
            )
        argv = captured[0]
        self.assertEqual(argv[0], "ssh")
        self.assertIn("git@127.0.0.1", argv)
        self.assertEqual(
            argv[-1], "blue-gitserver-merge app.git w1/feat"
        )
        self.assertEqual(result["state"], "merged")
        self.assertEqual(result["sha"], "a" * 40)

    def test_merge_refusal_carries_the_verb_code(self):
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(
                docker, "_keypair",
                return_value=(Path("/k"), Path("/k.pub")),
            ))
            enter(mock.patch.object(
                docker, "_gitserver_port", return_value=8901
            ))
            os.environ.pop("BLUEDIRECTOR_DOCKER", None)
            enter(mock.patch.object(
                gitserver, "sh",
                return_value=_proc(
                    3, "non_fast_forward w1/f does not descend from main"
                ),
            ))
            with self.assertRaises(gitserver.MergeRefused) as e:
                gitserver.merge_branch(
                    "ssh://git@gitserver/app.git", "w1/f"
                )
        self.assertEqual(e.exception.code, "non_fast_forward")

    def test_merge_local_path_refused(self):
        with self.assertRaisesRegex(BsecError, "worktree merge"):
            gitserver.merge_branch("/tmp/app.git", "feat")

    def test_store_reachable_distinguishes_refusal_from_transport(self):
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(
                docker, "_keypair",
                return_value=(Path("/k"), Path("/k.pub")),
            ))
            enter(mock.patch.object(
                docker, "_gitserver_port", return_value=8901
            ))
            os.environ.pop("BLUEDIRECTOR_DOCKER", None)
            enter(mock.patch.object(
                gitserver, "sh", return_value=_proc(1)
            ))
            self.assertTrue(gitserver.store_reachable())
            enter(mock.patch.object(
                gitserver, "sh", return_value=_proc(255)
            ))
            self.assertFalse(gitserver.store_reachable())

    def test_container_mode_uses_the_seeded_key_and_alias(self):
        captured = []

        def fake_sh(argv, **kw):
            captured.append(argv)
            return _proc(0, "exists /srv/git/app.git")

        with tempfile.TemporaryDirectory() as tmp:
            seed = Path(tmp) / "gitserver_key"
            seed.write_text("key")
            with contextlib.ExitStack() as stack:
                enter = stack.enter_context
                enter(self._env(docker_mode=True))
                enter(mock.patch.dict(
                    os.environ,
                    {"BLUE_GITSERVER_KEY": str(seed),
                     "BLUE_GITSERVER_PORT": "8901"},
                    clear=False,
                ))
                enter(mock.patch.object(
                    gitserver, "sh", side_effect=fake_sh
                ))
                gitserver.init_store_repo("app", "main")
        argv = captured[0]
        self.assertIn(str(seed), argv)
        self.assertIn("git@host.docker.internal", argv)
        self.assertIn("8901", argv)


class SeedStoreRepoContainerTest(unittest.TestCase):
    """seed_store_repo inside the dockerized director — no docker
    exec; the init verb provisions server-side, pushes go over the
    gitserver alias."""

    def test_container_mode_seeds_over_ssh(self):
        from bsec import docker as bdocker

        calls = []

        def fake_sh(argv, **kw):
            calls.append(argv)
            return _proc(0, "main" if "symbolic-ref" in argv else "")

        with tempfile.TemporaryDirectory() as tmp:
            seed = Path(tmp) / "gitserver_key"
            seed.write_text("key")
            with contextlib.ExitStack() as stack:
                enter = stack.enter_context
                enter(mock.patch.dict(
                    os.environ,
                    {"BLUEDIRECTOR_DOCKER": "1",
                     "BLUE_GITSERVER_KEY": str(seed),
                     "BLUE_GITSERVER_PORT": "8901"},
                    clear=False,
                ))
                init = enter(mock.patch.object(
                    gitserver, "init_store_repo", return_value="created"
                ))
                enter(mock.patch.object(
                    gitserver, "wire_git_env",
                    return_value={"GIT_SSH_COMMAND": "ssh -i /seed/key"},
                ))
                enter(mock.patch.object(bdocker, "sh", side_effect=fake_sh))
                url = bdocker.seed_store_repo("app", Path("/tmp/app"))
        init.assert_called_once_with("app", "main")
        self.assertEqual(url, "ssh://git@host.docker.internal:8901/app.git")
        pushes = [a for a in calls if "push" in a]
        self.assertEqual(len(pushes), 2)
        self.assertTrue(
            all("ssh://git@host.docker.internal:8901/app.git" in a
                for a in pushes)
        )

    def test_container_probe_reads_the_bind_mount(self):
        from bsec import docker as bdocker

        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.dict(
                os.environ, {"BLUEDIRECTOR_DOCKER": "1"}, clear=False
            ))
            enter(mock.patch.object(
                gitserver, "store_dir", return_value=Path("/no/repos")
            ))
            self.assertFalse(bdocker.store_has_repo("app"))
            enter(mock.patch.object(
                bdocker, "_docker",
                side_effect=AssertionError("docker exec in container"),
            ))
            self.assertFalse(bdocker.store_has_repo("app"))

    def test_container_require_uses_the_wire_probe(self):
        from bsec import docker as bdocker

        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.dict(
                os.environ, {"BLUEDIRECTOR_DOCKER": "1"}, clear=False
            ))
            enter(mock.patch.object(
                gitserver, "store_reachable", return_value=True
            ))
            bdocker.require_gitserver()
            enter(mock.patch.object(
                gitserver, "store_reachable", return_value=False
            ))
            with self.assertRaisesRegex(BsecError, "unreachable"):
                bdocker.require_gitserver()


class SessionTagHelpersTest(unittest.TestCase):
    """``tag_session``/``remote_refs`` — real git on local paths,
    the ssh route faked."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        work = self.root / "work"
        work.mkdir()
        _git("init", "-b", "main", cwd=work)
        _git("config", "user.email", "t@t", cwd=work)
        _git("config", "user.name", "t", cwd=work)
        (work / "f").write_text("x\n")
        _git("add", "f", cwd=work)
        _git("commit", "-m", "c1", cwd=work)
        store = self.root / "store"
        store.mkdir()
        _git("clone", "--bare", str(work), str(store / "app.git"))
        self.repo = store / "app.git"
        self.sha = _git(
            "-C", str(work), "rev-parse", "HEAD"
        ).stdout.strip()

    def test_local_tag_create_idempotent_and_conflicting(self):
        out = gitserver.tag_session(
            str(self.repo), "session/s1", self.sha, "msg"
        )
        self.assertEqual(out["state"], "tagged")
        self.assertEqual(out["sha"], self.sha)
        kind = _git(
            "-C", str(self.repo), "for-each-ref",
            "--format=%(objecttype)", "refs/tags/session/s1",
        ).stdout.strip()
        self.assertEqual(kind, "tag")  # annotated
        again = gitserver.tag_session(
            str(self.repo), "session/s1", self.sha
        )
        self.assertEqual(again["state"], "exists")

    def test_bad_tag_and_target_are_refused(self):
        with self.assertRaisesRegex(BsecError, "session/<id>"):
            gitserver.tag_session(str(self.repo), "v1", self.sha)
        with self.assertRaisesRegex(BsecError, "not a commit"):
            gitserver.tag_session(
                str(self.repo), "session/s1", "nope-ref"
            )

    def test_url_routes_to_the_tag_verb(self):
        captured = []

        def fake_sh(argv, **kw):
            captured.append(argv)
            return _proc(0, f"tagged session/s1 {self.sha}")

        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(
                docker, "_keypair",
                return_value=(self.root / "k", self.root / "k.pub"),
            ))
            enter(mock.patch.object(
                docker, "_gitserver_port", return_value=8901
            ))
            os.environ.pop("BLUEDIRECTOR_DOCKER", None)
            enter(mock.patch.object(
                gitserver, "sh", side_effect=fake_sh
            ))
            out = gitserver.tag_session(
                "ssh://git@gitserver/app.git",
                "session/s1", self.sha, "a message with spaces",
            )
        argv = captured[0]
        self.assertEqual(argv[0], "ssh")
        self.assertIn("git@127.0.0.1", argv)
        self.assertEqual(
            argv[-1],
            f"blue-gitserver-tag app.git session/s1 {self.sha} "
            "a message with spaces",
        )
        self.assertEqual(out["state"], "tagged")
        self.assertEqual(out["sha"], self.sha)

    def test_remote_refs_peels_annotated_session_tags(self):
        # one annotated + one lightweight session tag
        _git("-C", str(self.repo),
             "-c", "user.name=t", "-c", "user.email=t@t",
             "tag", "-a", "-m", "m", "session/ann", self.sha)
        _git("-C", str(self.repo), "tag", "session/light", self.sha)
        out = gitserver.remote_refs(str(self.repo))
        self.assertEqual(out["head"], self.sha)
        self.assertEqual(out["heads"], {"main": self.sha})
        # Both forms peel to the commit sha.
        self.assertEqual(
            out["session_tags"],
            {"session/ann": self.sha, "session/light": self.sha},
        )

    def test_cmd_tag_and_refs_use_the_bind_store(self):
        store = self.root / "gitserver" / "repos"
        store.mkdir(parents=True)
        _git("clone", "--bare", str(self.repo), str(store / "app.git"))
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(
                docker, "_docker_dir", return_value=self.root
            ))
            enter(mock.patch.object(
                gitserver, "store_mode", return_value="bind"
            ))
            gitserver.cmd_tag("app", "session/s1", self.sha)
            gitserver.cmd_refs("app")
        kind = _git(
            "-C", str(store / "app.git"), "for-each-ref",
            "--format=%(objecttype)", "refs/tags/session/s1",
        ).stdout.strip()
        self.assertEqual(kind, "tag")


class MigrateTest(unittest.TestCase):
    """``cmd_migrate`` — config text surgery + origin repoint; the
    store seeding call is mocked, the checkouts are real git."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        # The canonical local checkout the seed would publish from.
        canon = self.root / "canon"
        canon.mkdir()
        _git("init", "-b", "main", cwd=canon)
        _git("config", "user.email", "t@t", cwd=canon)
        _git("config", "user.name", "t", cwd=canon)
        _git("commit", "--allow-empty", "-m", "base", cwd=canon)
        self.canon = canon
        # The host user's live checkout (origin points at the old
        # local path — migrate repoints it).
        hostproj = self.root / "hostprojects"
        hostproj.mkdir()
        _git("clone", str(canon), str(hostproj / "app"))
        self.host_checkout = hostproj / "app"
        self.cfg = self.root / "agent_config.yaml"
        self.cfg.write_text(
            "agent:\n"
            "  runner:\n"
            "    agent_users:\n"
            "      dockerized:\n"
            "        runtime: docker\n"
            "        path: \"~/projects\"\n"
            "        projects:\n"
            "          app:\n"
            f"            repo: \"{canon}\"\n"
            "      hostuser:\n"
            f"        path: \"{hostproj}\"\n"
            "        projects:\n"
            "          app:\n"
            f"            repo: \"{canon}\"\n",
            encoding="utf-8",
        )

    def _migrate(self, projects=None, cfg=None, sh_patch=None):
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(docker, "require_gitserver"))
            enter(mock.patch.object(
                docker, "seed_store_repo",
                return_value="ssh://git@127.0.0.1:8901/app.git",
            ))
            enter(mock.patch.object(
                docker, "_gitserver_port", return_value=8901
            ))
            enter(mock.patch.object(
                gitserver, "_remotes_file",
                return_value=self.root / "remotes.yaml",
            ))
            if sh_patch is not None:
                enter(mock.patch.object(gitserver, "sh",
                                        side_effect=sh_patch))
            gitserver.cmd_migrate(
                projects=projects,
                config_path=str(cfg or self.cfg),
            )

    def _repos(self, cfg=None):
        import yaml

        users = yaml.safe_load((cfg or self.cfg).read_text())["agent"][
            "runner"
        ]["agent_users"]
        return {
            u: (s.get("projects") or {})
            for u, s in users.items()
        }

    def test_migrates_local_path_repos_per_runtime(self):
        self._migrate()
        repos = self._repos()
        self.assertEqual(
            repos["dockerized"]["app"]["repo"],
            "ssh://git@host.docker.internal:8901/app.git",
        )
        self.assertEqual(
            repos["hostuser"]["app"]["repo"],
            "ssh://git@127.0.0.1:8901/app.git",
        )
        # The host checkout's origin got repointed; the canonical
        # source keeps its own remote shape.
        origin = _git(
            "-C", str(self.host_checkout), "remote", "get-url",
            "origin",
        ).stdout.strip()
        self.assertEqual(
            origin, "ssh://git@127.0.0.1:8901/app.git"
        )

    def test_already_migrated_and_filtered_projects(self):
        self._migrate()  # first pass
        self._migrate(projects=["other"])  # nothing matches
        self._migrate()                    # idempotent: all ssh://
        repos = self._repos()
        self.assertTrue(
            repos["dockerized"]["app"]["repo"].startswith("ssh://")
        )

    def test_repoints_origin_when_repo_already_on_store(self):
        """`repo:` is already a store URL but the host checkout's
        origin still points at the pre-migration remote (the old
        two-remote layout) — the repoint pass converges it without
        rewriting the config."""
        cfg = self.root / "store_config.yaml"
        cfg.write_text(
            "agent:\n"
            "  runner:\n"
            "    agent_users:\n"
            "      dockerized:\n"
            "        runtime: docker\n"
            "        path: \"~/projects\"\n"
            "        projects:\n"
            "          app:\n"
            "            repo: \"ssh://git@gitserver/app.git\"\n"
            "      hostuser:\n"
            f"        path: \"{self.host_checkout.parent}\"\n"
            "        projects:\n"
            "          app:\n"
            "            repo: \"ssh://git@127.0.0.1:8901/app.git\"\n",
            encoding="utf-8",
        )
        # The host checkout's origin still points at the local path
        # the beta script left behind.
        self.assertEqual(
            _git("-C", str(self.host_checkout), "remote", "get-url",
                 "origin").stdout.strip(),
            str(self.canon),
        )
        self._migrate(cfg=cfg)
        # The host entry was already a store URL; the docker entry
        # on the retired `gitserver` alias got rewritten to the
        # canonical host-gateway form.
        repos = self._repos(cfg)
        self.assertEqual(
            repos["hostuser"]["app"]["repo"],
            "ssh://git@127.0.0.1:8901/app.git",
        )
        self.assertEqual(
            repos["dockerized"]["app"]["repo"],
            "ssh://git@host.docker.internal:8901/app.git",
        )
        self.assertEqual(
            _git("-C", str(self.host_checkout), "remote", "get-url",
                 "origin").stdout.strip(),
            "ssh://git@127.0.0.1:8901/app.git",
        )
        # Converged — a re-run reports nothing to do.
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self._migrate(cfg=cfg)
        self.assertIn("nothing to migrate", out.getvalue())

    def test_repoint_pass_respects_the_project_filter(self):
        """`bsec gitserver migrate <p>` scopes the already-store
        repoint pass too — other projects' checkouts stay untouched."""
        cfg = self.root / "store_config.yaml"
        cfg.write_text(
            "agent:\n"
            "  runner:\n"
            "    agent_users:\n"
            "      hostuser:\n"
            f"        path: \"{self.host_checkout.parent}\"\n"
            "        projects:\n"
            "          app:\n"
            "            repo: \"ssh://git@127.0.0.1:8901/app.git\"\n",
            encoding="utf-8",
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self._migrate(projects=["other"], cfg=cfg)
        self.assertIn("nothing to migrate", out.getvalue())
        self.assertEqual(
            _git("-C", str(self.host_checkout), "remote", "get-url",
                 "origin").stdout.strip(),
            str(self.canon),
        )

    def test_missing_checkout_leaves_the_entry(self):
        (self.canon / ".git").rename(self.root / "saved-git")
        try:
            self._migrate()
        finally:
            (self.root / "saved-git").rename(self.canon / ".git")
        repos = self._repos()
        self.assertEqual(
            repos["dockerized"]["app"]["repo"], str(self.canon)
        )

    def _remote_cfg(self, url: str) -> Path:
        """Both runtimes register `app` with a remote-URL repo:."""
        cfg = self.root / "remote_config.yaml"
        cfg.write_text(
            "agent:\n"
            "  runner:\n"
            "    agent_users:\n"
            "      dockerized:\n"
            "        runtime: docker\n"
            "        path: \"~/projects\"\n"
            "        projects:\n"
            "          app:\n"
            f"            repo: \"{url}\"\n"
            "      hostuser:\n"
            f"        path: \"{self.host_checkout.parent}\"\n"
            "        projects:\n"
            "          app:\n"
            f"            repo: \"{url}\"\n",
            encoding="utf-8",
        )
        return cfg

    def _shunt_clones(self, src: Path, cloned: list):
        """Redirect `git clone <url> <dest>` at a local fixture repo —
        the remote URL never leaves the test host."""
        real_sh = gitserver.sh

        def fake_sh(argv, **kw):
            if argv[:2] == ["git", "clone"]:
                cloned.append(argv)
                argv = ["git", "clone", "--quiet", str(src), argv[-1]]
            return real_sh(argv, **kw)

        return fake_sh

    def test_migrates_remote_urls_and_records_github_upstream(self):
        url = "https://github.com/o/app.git"
        cfg = self._remote_cfg(url)
        cloned = []
        self._migrate(cfg=cfg, sh_patch=self._shunt_clones(
            self.canon, cloned))
        # cloned once, seeded once — both users' repo: rewritten.
        self.assertEqual(len(cloned), 1)
        self.assertEqual(cloned[0][-2], url)
        repos = self._repos(cfg)
        self.assertEqual(
            repos["dockerized"]["app"]["repo"],
            "ssh://git@host.docker.internal:8901/app.git",
        )
        self.assertEqual(
            repos["hostuser"]["app"]["repo"],
            "ssh://git@127.0.0.1:8901/app.git",
        )
        origin = _git(
            "-C", str(self.host_checkout), "remote", "get-url",
            "origin",
        ).stdout.strip()
        self.assertEqual(origin, "ssh://git@127.0.0.1:8901/app.git")
        # The GitHub import URL is recorded for `bsec gitserver mirror`.
        import yaml as _yaml

        remotes = _yaml.safe_load(
            (self.root / "remotes.yaml").read_text()
        )
        self.assertEqual(remotes["projects"]["app"], url)
        # Re-run converges — the store URLs are skipped.
        self._migrate(cfg=cfg, sh_patch=self._shunt_clones(
            self.canon, cloned))
        self.assertEqual(len(cloned), 1)

    def test_non_github_remote_migrates_without_upstream_record(self):
        url = "ssh://git@git.example.com:2222/app.git"
        cfg = self._remote_cfg(url)
        self._migrate(cfg=cfg, sh_patch=self._shunt_clones(
            self.canon, []))
        repos = self._repos(cfg)
        self.assertEqual(
            repos["dockerized"]["app"]["repo"],
            "ssh://git@host.docker.internal:8901/app.git",
        )
        self.assertFalse((self.root / "remotes.yaml").exists())

    def test_failed_remote_clone_leaves_the_entry(self):
        url = "https://github.com/o/app.git"
        cfg = self._remote_cfg(url)

        def failing(argv, **kw):
            if argv[:2] == ["git", "clone"]:
                raise gitserver.BsecError("clone failed")
            return gitserver.sh(argv, **kw)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self._migrate(cfg=cfg, sh_patch=failing)
        repos = self._repos(cfg)
        self.assertEqual(repos["dockerized"]["app"]["repo"], url)
        self.assertIn("left as-is", out.getvalue())

    def test_is_store_url_forms(self):
        self.assertTrue(
            gitserver._is_store_url("ssh://git@gitserver/app.git", 8901)
        )
        self.assertTrue(
            gitserver._is_store_url(
                "ssh://git@127.0.0.1:8901/app.git", 8901)
        )
        self.assertTrue(
            gitserver._is_store_url(
                "ssh://git@host.docker.internal:8901/app.git", 8901)
        )
        # Same host, wrong port — NOT the store.
        self.assertFalse(
            gitserver._is_store_url(
                "ssh://git@127.0.0.1:2222/app.git", 8901)
        )
        self.assertFalse(
            gitserver._is_store_url(
                "ssh://git@example.com:8901/app.git", 8901)
        )
        self.assertFalse(
            gitserver._is_store_url("https://github.com/o/app.git", 8901)
        )


class PullInstructionsTest(unittest.TestCase):
    """``cmd_pull_instructions`` — origin-model pull text: the store
    URL IS origin (clone or `remote set-url`); no `blue` remote."""

    def test_instructions_use_origin_not_a_blue_remote(self):
        out = io.StringIO()
        with mock.patch.object(
            docker, "_gitserver_port", return_value=8901
        ), contextlib.redirect_stdout(out):
            docker.cmd_pull_instructions("app")
        text = out.getvalue()
        self.assertIn(
            "ssh://git@127.0.0.1:8901/app.git", text)
        self.assertIn("remote set-url origin", text)
        self.assertIn("fetch origin", text)
        self.assertNotIn("blue", text)


if __name__ == "__main__":
    unittest.main()
