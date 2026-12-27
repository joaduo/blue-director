"""`bsec project add|list` — canonical-repo minting via the resolved
`setup_new_project` script (seed commit so dispatch can branch),
comment-preserving yaml registration, user resolution, the refusal
paths, and shell-level coverage of the default script itself."""

import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from bsec import projects

SCRIPT = (
    Path(projects.__file__).resolve().parent.parent
    / "blue-agent" / "scripts" / "setup_new_project.sh"
)

CONFIG = """\
# top-of-file comment — must survive edits
agent:
  runner:
    agent_user_setup_scripts:
      setup_project: "scripts/setup_project.sh"
    agent_users:
      work:
        path: "~/projects"
        projects:
          existing:
            repo: "/src/existing"
      worker:
        path: "~/projects"
        projects:
          blue:
            repo: "/src/blue"  # keep me

      # secretary:             # the secretary home user — do NOT hand-
      #   path: "~/projects"   # write this
"""


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


class _TmpConfig:
    """Tempdir with the stock agent_config.yaml."""

    def __init__(self, text=CONFIG):
        self._td = tempfile.TemporaryDirectory()
        self.dir = Path(self._td.name)
        self.config = self.dir / "agent_config.yaml"
        self.config.write_text(text)

    def cleanup(self):
        self._td.cleanup()

    def yaml(self) -> dict:
        return yaml.safe_load(self.config.read_text())


class ProjectAddTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _TmpConfig()
        self.addCleanup(self.tmp.cleanup)
        self.repo = self.tmp.dir / "src" / "foo"

    def _projects_of(self, user: str) -> dict:
        users = self.tmp.yaml()["agent"]["runner"]["agent_users"]
        return (users.get(user) or {}).get("projects") or {}

    def test_add_creates_seeded_repo_and_registers(self):
        projects.cmd_project_add(
            "foo",
            user="work",
            repo_path=str(self.repo),
            canonical="host", config_path=str(self.tmp.config),
        )
        self.assertTrue((self.repo / ".git").is_dir())
        self.assertEqual(_git(self.repo, "rev-list", "--count", "HEAD"), "1")
        self.assertEqual(_git(self.repo, "branch", "--show-current"), "main")
        self.assertTrue((self.repo / "README.md").is_file())
        entry = self._projects_of("work")["foo"]
        self.assertEqual(entry["repo"], str(self.repo))

    def test_add_preserves_comments_and_places_entry(self):
        projects.cmd_project_add(
            "foo",
            user="work",
            repo_path=str(self.repo),
            canonical="host", config_path=str(self.tmp.config),
        )
        text = self.tmp.config.read_text()
        self.assertIn("# top-of-file comment", text)
        self.assertIn('repo: "/src/blue"  # keep me', text)
        self.assertIn("#   path: ", text)  # commented secretary block
        # landed inside work's projects block, before `worker:`
        self.assertLess(text.index('"foo":'), text.index("worker:"))
        self.assertLess(
            text.index('repo: "/src/existing"'), text.index('"foo":')
        )

    def test_add_default_user_prefers_personal(self):
        projects.cmd_project_add(
            "foo",
            repo_path=str(self.repo),
            canonical="host", config_path=str(self.tmp.config),
        )
        self.assertIn("foo", self._projects_of("worker"))
        self.assertNotIn("foo", self._projects_of("work"))

    def test_add_default_user_sole_configured(self):
        tmp = _TmpConfig(
            "agent:\n  runner:\n    agent_users:\n"
            "      solo:\n        path: \"~/projects\"\n"
        )
        self.addCleanup(tmp.cleanup)
        repo = tmp.dir / "r"
        projects.cmd_project_add(
            "foo", repo_path=str(repo), canonical="host", config_path=str(tmp.config)
        )
        users = tmp.yaml()["agent"]["runner"]["agent_users"]
        self.assertEqual(
            users["solo"]["projects"]["foo"]["repo"], str(repo)
        )

    def test_add_creates_missing_projects_key(self):
        tmp = _TmpConfig(
            "agent:\n  runner:\n    agent_users:\n"
            "      solo:\n        path: \"~/projects\"\n"
        )
        self.addCleanup(tmp.cleanup)
        projects.cmd_project_add(
            "foo",
            repo_path=str(tmp.dir / "r"),
            canonical="host", config_path=str(tmp.config),
        )
        users = tmp.yaml()["agent"]["runner"]["agent_users"]
        self.assertEqual(
            users["solo"]["projects"]["foo"]["repo"], str(tmp.dir / "r")
        )
        # inserted inside the user's block, after `path:`
        text = tmp.config.read_text()
        self.assertLess(text.index("path:"), text.index("projects:"))

    def test_add_legacy_agent_level_users(self):
        tmp = _TmpConfig(
            "agent:\n  agent_users:\n"
            "    work:\n      path: \"~/projects\"\n      projects: {}\n"
        )
        self.addCleanup(tmp.cleanup)
        projects.cmd_project_add(
            "foo",
            user="work",
            repo_path=str(tmp.dir / "r"),
            canonical="host", config_path=str(tmp.config),
        )
        users = tmp.yaml()["agent"]["agent_users"]
        self.assertEqual(
            users["work"]["projects"]["foo"]["repo"], str(tmp.dir / "r")
        )

    def test_add_default_repo_path_is_home_src(self):
        with mock.patch.object(
            Path, "home", return_value=self.tmp.dir
        ):
            projects.cmd_project_add(
                "foo", user="work", canonical="host", config_path=str(self.tmp.config)
            )
        repo = self.tmp.dir / "src" / "foo"
        self.assertTrue((repo / ".git").is_dir())
        self.assertEqual(
            self._projects_of("work")["foo"]["repo"], str(repo)
        )

    def test_add_prints_user_add_hint_when_os_user_missing(self):
        out = io.StringIO()
        with mock.patch.object(projects, "user_exists", lambda n: False):
            with contextlib.redirect_stdout(out):
                projects.cmd_project_add(
                    "foo",
                    user="work",
                    repo_path=str(self.repo),
                    canonical="host", config_path=str(self.tmp.config),
                )
        self.assertIn("bsec user add work", out.getvalue())

    # -- refusals ----------------------------------------------------

    def _assert_refused(self, needle: str, **kwargs):
        kwargs.setdefault("repo_path", str(self.repo))
        kwargs.setdefault("canonical", "host")
        kwargs.setdefault("config_path", str(self.tmp.config))
        with self.assertRaisesRegex(projects.BsecError, needle):
            projects.cmd_project_add("foo", **kwargs)
        self.assertFalse((self.repo / ".git").exists())
        self.assertNotIn("foo", self._projects_of("work"))

    def test_refuses_existing_name(self):
        with self.assertRaisesRegex(projects.BsecError, "already exists"):
            projects.cmd_project_add(
                "existing", user="work", canonical="host", config_path=str(self.tmp.config)
            )

    def test_refuses_unknown_user(self):
        self._assert_refused("not in agent_users", user="ghost")

    def test_refuses_ambiguous_default_user(self):
        tmp = _TmpConfig(
            "agent:\n  runner:\n    agent_users:\n"
            "      a:\n        path: \"~/projects\"\n"
            "      b:\n        path: \"~/projects\"\n"
        )
        self.addCleanup(tmp.cleanup)
        with self.assertRaisesRegex(projects.BsecError, "--user"):
            projects.cmd_project_add(
                "foo",
                repo_path=str(tmp.dir / "r"),
                canonical="host", config_path=str(tmp.config),
            )

    def test_refuses_no_agent_users(self):
        tmp = _TmpConfig("agent: {}\n")
        self.addCleanup(tmp.cleanup)
        with self.assertRaisesRegex(projects.BsecError, "no agent_users"):
            projects.cmd_project_add(
                "foo",
                repo_path=str(tmp.dir / "r"),
                canonical="host", config_path=str(tmp.config),
            )

    def test_refuses_nonempty_repo_dir(self):
        self.repo.mkdir(parents=True)
        (self.repo / "junk").write_text("x")
        self._assert_refused("not empty", user="work")

    def test_refuses_missing_config(self):
        with self.assertRaisesRegex(projects.BsecError, "not found"):
            projects.cmd_project_add(
                "foo",
                user="work",
                repo_path=str(self.repo),
                canonical="host", config_path=str(self.tmp.dir / "nope.yaml"),
            )

    def test_refuses_bad_name(self):
        for bad in ("a/b", "a b", ".hidden", "..", "-x"):
            with self.assertRaisesRegex(projects.BsecError, "invalid"):
                projects.cmd_project_add(
                    bad, user="work", canonical="host", config_path=str(self.tmp.config)
                )

    def test_refuses_flow_style_projects(self):
        tmp = _TmpConfig(
            "agent:\n  runner:\n    agent_users:\n"
            "      work:\n        path: \"~/projects\"\n"
            "        projects: {a: {repo: /x}}\n"
        )
        self.addCleanup(tmp.cleanup)
        with self.assertRaisesRegex(projects.BsecError, "inline value"):
            projects.cmd_project_add(
                "foo",
                user="work",
                repo_path=str(tmp.dir / "r"),
                canonical="host", config_path=str(tmp.config),
            )


class SetupNewProjectScriptTest(unittest.TestCase):
    """Shell-level coverage of scripts/setup_new_project.sh — the
    default repo minter `project add` shells out to."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)
        self.repo = self.dir / "repo"

    def _run(self, **env) -> subprocess.CompletedProcess:
        full = {
            "REPO_PATH": str(self.repo),
            "PROJECT_NAME": "foo",
            **{k: v for k, v in env.items() if v is not None},
        }
        return subprocess.run(
            ["env", *[f"{k}={v}" for k, v in full.items()],
             "bash", str(SCRIPT)],
            capture_output=True,
            text=True,
        )

    def test_mints_seeded_repo(self):
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("setup_new_project[foo]: repo ready", r.stdout)
        self.assertEqual((self.repo / "README.md").read_text(), "# foo\n")
        self.assertEqual(_git(self.repo, "rev-list", "--count", "HEAD"), "1")
        self.assertEqual(_git(self.repo, "branch", "--show-current"), "main")

    def test_rerun_on_seeded_repo_is_noop(self):
        self.assertEqual(self._run().returncode, 0)
        r = self._run(SEED_FILES="/nonexistent:x")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already seeded", r.stdout)
        self.assertEqual(_git(self.repo, "rev-list", "--count", "HEAD"), "1")

    def test_refuses_nonempty_foreign_dir(self):
        self.repo.mkdir(parents=True)
        (self.repo / "junk").write_text("x")
        r = self._run()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not empty", r.stderr)
        self.assertFalse((self.repo / ".git").exists())

    def test_refuses_dirty_unborn_head(self):
        self.repo.mkdir(parents=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "init", "-q"], check=True
        )
        (self.repo / "dirty").write_text("x")
        r = self._run()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unborn HEAD", r.stderr)

    def test_custom_seed_files(self):
        lic = self.dir / "LICENSE.src"
        lic.write_text("GPL\n")
        gi = self.dir / "gitignore.src"
        gi.write_text("node_modules\n")
        r = self._run(
            SEED_BRANCH="dev",
            SEED_FILES=f"{lic}:LICENSE\n{gi}:.gitignore",
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.repo / "LICENSE").read_text(), "GPL\n")
        self.assertEqual(
            (self.repo / ".gitignore").read_text(), "node_modules\n"
        )
        # The default README is part of the seed unless a pair
        # provides one — SEED_FILES no longer suppresses it.
        self.assertEqual((self.repo / "README.md").read_text(), "# foo\n")
        self.assertEqual(_git(self.repo, "rev-list", "--count", "HEAD"), "1")
        self.assertEqual(_git(self.repo, "branch", "--show-current"), "dev")

    def test_bad_seed_files_refused_before_minting(self):
        r = self._run(SEED_FILES="/nonexistent:x")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not found", r.stderr)
        self.assertFalse(self.repo.exists())


class SetupNewProjectOverrideTest(unittest.TestCase):
    """`project add` resolves `setup_new_project` through the
    setup_scripts maps (config → user layers)."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)
        self.repo = self.dir / "repo"
        self.record = self.dir / "recorded_env"

    def _fake_script(self, name="fake_mint.sh") -> Path:
        """Recorder minter: logs the env contract, seeds its own file."""
        p = self.dir / name
        p.write_text(
            "#!/bin/bash\n"
            "set -euo pipefail\n"
            f"{{ env | grep -E '^(REPO_PATH|PROJECT_NAME|SEED_BRANCH)='; }} "
            f"> {self.record}\n"
            f"touch {self.dir / name}.ran\n"
            "git init -q -b \"$SEED_BRANCH\" \"$REPO_PATH\"\n"
            "echo custom > \"$REPO_PATH\"/CUSTOM_SEED\n"
            "git -C \"$REPO_PATH\" add -A\n"
            "git -C \"$REPO_PATH\" -c user.email=t@t -c user.name=t "
            "commit -qm seeded\n"
        )
        p.chmod(0o755)
        return p

    def _config(self, text: str) -> Path:
        cfg = self.dir / "agent_config.yaml"
        cfg.write_text(text)
        return cfg

    def _add(self, cfg: Path, **kw):
        kw.setdefault("user", "work")
        kw.setdefault("repo_path", str(self.repo))
        kw.setdefault("canonical", "host")
        kw.setdefault("config_path", str(cfg))
        projects.cmd_project_add("foo", **kw)

    def test_config_level_override_runs_custom_script(self):
        fake = self._fake_script()
        cfg = self._config(
            "agent:\n  runner:\n"
            "    agent_user_setup_scripts:\n"
            f"      setup_new_project: \"{fake}\"\n"
            "    agent_users:\n"
            "      work:\n        path: \"~/projects\"\n"
        )
        self._add(cfg)
        self.assertTrue(self.record.is_file())
        env_text = self.record.read_text()
        self.assertIn(f"REPO_PATH={self.repo}", env_text)
        self.assertIn("PROJECT_NAME=foo", env_text)
        self.assertIn("SEED_BRANCH=main", env_text)
        self.assertTrue((self.repo / "CUSTOM_SEED").is_file())
        self.assertFalse((self.repo / "README.md").exists())
        self.assertEqual(_git(self.repo, "rev-list", "--count", "HEAD"), "1")
        entry = self._projects_of(cfg)["foo"]
        self.assertEqual(entry["repo"], str(self.repo))

    def test_user_level_override_beats_config(self):
        cfg_fake = self._fake_script("cfg_fake.sh")
        user_fake = self._fake_script("user_fake.sh")
        cfg = self._config(
            "agent:\n  runner:\n"
            "    agent_user_setup_scripts:\n"
            f"      setup_new_project: \"{cfg_fake}\"\n"
            "    agent_users:\n"
            "      work:\n"
            "        path: \"~/projects\"\n"
            "        setup_scripts:\n"
            f"          setup_new_project: \"{user_fake}\"\n"
        )
        self._add(cfg)
        self.assertTrue((self.dir / "user_fake.sh.ran").exists())
        self.assertFalse((self.dir / "cfg_fake.sh.ran").exists())

    def test_missing_override_script_refuses_before_minting(self):
        cfg = self._config(
            "agent:\n  runner:\n"
            "    agent_user_setup_scripts:\n"
            "      setup_new_project: \"/nonexistent/mint.sh\"\n"
            "    agent_users:\n"
            "      work:\n        path: \"~/projects\"\n"
        )
        with self.assertRaisesRegex(projects.BsecError, "not found"):
            self._add(cfg)
        self.assertFalse(self.repo.exists())
        self.assertNotIn("foo", self._projects_of(cfg))

    def test_default_invokes_packaged_script(self):
        cfg = self._config(
            "agent:\n  runner:\n"
            "    agent_users:\n"
            "      work:\n        path: \"~/projects\"\n"
        )
        with mock.patch.object(projects, "sh", wraps=projects.sh) as spy:
            self._add(cfg)
        env_calls = [
            c.args[0] for c in spy.call_args_list if c.args[0][0] == "env"
        ]
        self.assertEqual(len(env_calls), 1)
        argv = env_calls[0]
        self.assertIn(f"REPO_PATH={self.repo}", argv)
        self.assertEqual(argv[-2], "bash")
        self.assertTrue(argv[-1].endswith("setup_new_project.sh"))
        self.assertTrue((self.repo / "README.md").is_file())

    def _projects_of(self, cfg: Path) -> dict:
        users = yaml.safe_load(cfg.read_text())["agent"]["runner"][
            "agent_users"
        ]
        return (users.get("work") or {}).get("projects") or {}


RM_CONFIG = """\
# top-of-file comment — must survive edits
agent:
  runner:
    agent_users:
      work:
        path: "~/projects"
        projects:
          existing:
            repo: "/src/existing"
          foo:
            repo: "/src/foo-work"
            # inside foo — goes away with it
            kind: "extra"
          # sibling comment — stays
      worker:
        path: "~/projects"
        projects:
          foo:
            repo: "/src/foo-worker"
          blue:
            repo: "/src/blue"  # keep me

      # secretary:             # the secretary home user — do NOT hand-
      #   path: "~/projects"   # write this
"""


class ProjectRmTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _TmpConfig(RM_CONFIG)
        self.addCleanup(self.tmp.cleanup)

    def _projects_of(self, user: str) -> dict:
        users = self.tmp.yaml()["agent"]["runner"]["agent_users"]
        return (users.get(user) or {}).get("projects") or {}

    def _rm(self, name: str = "foo", **kw):
        kw.setdefault("config_path", str(self.tmp.config))
        return projects.cmd_project_rm(name, **kw)

    def test_rm_ambiguous_requires_user(self):
        with self.assertRaisesRegex(projects.BsecError, "--user"):
            self._rm()
        self.assertIn("foo", self._projects_of("work"))
        self.assertIn("foo", self._projects_of("worker"))

    def test_rm_removes_entry_preserving_comments_and_siblings(self):
        self._rm(user="work")
        work = self._projects_of("work")
        self.assertNotIn("foo", work)
        self.assertIn("existing", work)
        # the other user's same-named registration is untouched
        self.assertIn("foo", self._projects_of("worker"))
        text = self.tmp.config.read_text()
        self.assertIn("# top-of-file comment", text)
        self.assertIn("# sibling comment — stays", text)
        self.assertIn('repo: "/src/blue"  # keep me', text)
        self.assertIn("#   path: ", text)  # commented secretary block
        self.assertNotIn("inside foo", text)
        self.assertNotIn("kind:", text)

    def test_rm_drops_emptied_projects_key(self):
        tmp = _TmpConfig(
            "agent:\n  runner:\n    agent_users:\n"
            "      solo:\n        path: \"~/projects\"\n"
            "        projects:\n"
            "          foo:\n            repo: \"/src/foo\"\n"
        )
        self.addCleanup(tmp.cleanup)
        projects.cmd_project_rm("foo", config_path=str(tmp.config))
        solo = tmp.yaml()["agent"]["runner"]["agent_users"]["solo"]
        self.assertNotIn("projects", solo)
        self.assertNotIn("projects:", tmp.config.read_text())

    def test_rm_keeps_comment_only_projects_block(self):
        tmp = _TmpConfig(
            "agent:\n  runner:\n    agent_users:\n"
            "      solo:\n        path: \"~/projects\"\n"
            "        projects:\n"
            "          # example:\n"
            "          #   repo: \"git@example.com/x.git\"\n"
            "          foo:\n            repo: \"/src/foo\"\n"
        )
        self.addCleanup(tmp.cleanup)
        projects.cmd_project_rm("foo", config_path=str(tmp.config))
        text = tmp.config.read_text()
        self.assertIn("projects:", text)
        self.assertIn("# example:", text)
        solo = tmp.yaml()["agent"]["runner"]["agent_users"]["solo"]
        self.assertFalse(solo.get("projects"))

    def test_rm_removes_quoted_key(self):
        tmp = _TmpConfig(
            "agent:\n  runner:\n    agent_users:\n"
            "      solo:\n        path: \"~/projects\"\n"
            "        projects:\n"
            "          \"foo\":\n            repo: \"/src/foo\"\n"
            "          other:\n            repo: \"/src/other\"\n"
        )
        self.addCleanup(tmp.cleanup)
        projects.cmd_project_rm("foo", config_path=str(tmp.config))
        projects_map = tmp.yaml()["agent"]["runner"]["agent_users"][
            "solo"
        ]["projects"]
        self.assertEqual(list(projects_map), ["other"])

    def test_rm_refuses_unregistered(self):
        with self.assertRaisesRegex(projects.BsecError, "not registered"):
            self._rm("ghost", user="work")

    def test_rm_refuses_wrong_user_with_hint(self):
        with self.assertRaisesRegex(
            projects.BsecError, "not registered under 'work'"
        ):
            self._rm("blue", user="work")

    def test_rm_refuses_unknown_user(self):
        with self.assertRaisesRegex(projects.BsecError, "not in agent_users"):
            self._rm("foo", user="ghost")

    def test_rm_refuses_bad_name(self):
        with self.assertRaisesRegex(projects.BsecError, "invalid"):
            self._rm("a/b")

    # -- --delete-files ----------------------------------------------

    def _mint(self, name: str = "minted") -> Path:
        repo = self.tmp.dir / "src" / name
        projects.cmd_project_add(
            name,
            user="work",
            repo_path=str(repo),
            canonical="host", config_path=str(self.tmp.config),
        )
        return repo

    def test_rm_delete_files_removes_repo(self):
        repo = self._mint()
        self.assertTrue((repo / ".git").is_dir())
        self._rm("minted", user="work", delete_files=True)
        self.assertFalse(repo.exists())
        self.assertNotIn("minted", self._projects_of("work"))

    def test_rm_delete_files_keeps_non_repo_dir(self):
        repo = self.tmp.dir / "src" / "plain"
        repo.mkdir(parents=True)
        (repo / "data").write_text("x")
        tmp = _TmpConfig(
            "agent:\n  runner:\n    agent_users:\n"
            "      solo:\n        path: \"~/projects\"\n"
            "        projects:\n"
            f"          foo:\n            repo: \"{repo}\"\n"
        )
        self.addCleanup(tmp.cleanup)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            projects.cmd_project_rm(
                "foo", delete_files=True, config_path=str(tmp.config)
            )
        self.assertTrue(repo.is_dir())  # no .git — refused
        self.assertIn("no .git", out.getvalue())
        solo = tmp.yaml()["agent"]["runner"]["agent_users"]["solo"]
        self.assertFalse(solo.get("projects"))

    def test_rm_delete_files_missing_repo_still_unregisters(self):
        tmp = _TmpConfig(
            "agent:\n  runner:\n    agent_users:\n"
            "      solo:\n        path: \"~/projects\"\n"
            "        projects:\n"
            "          foo:\n            repo: \"/nonexistent/repo\"\n"
        )
        self.addCleanup(tmp.cleanup)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            projects.cmd_project_rm(
                "foo", delete_files=True, config_path=str(tmp.config)
            )
        self.assertIn("not found", out.getvalue())
        solo = tmp.yaml()["agent"]["runner"]["agent_users"]["solo"]
        self.assertFalse(solo.get("projects"))


class ProjectListTest(unittest.TestCase):
    def test_list_shows_registered_projects(self):
        tmp = _TmpConfig()
        self.addCleanup(tmp.cleanup)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            projects.cmd_project_list(str(tmp.config))
        text = out.getvalue()
        self.assertIn("existing", text)
        self.assertIn("user=work", text)
        self.assertIn("/src/existing", text)
        self.assertIn("blue", text)
        self.assertIn("user=worker", text)

    def test_list_no_users(self):
        tmp = _TmpConfig("agent: {}\n")
        self.addCleanup(tmp.cleanup)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            projects.cmd_project_list(str(tmp.config))
        self.assertIn("no agent_users", out.getvalue())


class CreateProjectTest(unittest.TestCase):
    """`create_project` — the shared core behind `bsec project add`
    and the secretary's project_create tool: repos_root resolution,
    skeleton seeding, the repo_url import flow, github preflights and
    the receive.deny* hardening."""

    CONFIG_TPL = """\
agent:
  projects:
    repos_root: "{root}"
  runner:
    agent_users:
      worker:
        path: "~/projects"
        projects:
          blue:
            repo: "/src/blue"
"""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)
        self.repos_root = self.dir / "sources"
        self.config = self.dir / "agent_config.yaml"
        self.config.write_text(
            self.CONFIG_TPL.replace("{root}", str(self.repos_root))
        )

    def _create(self, name="foo", **kw):
        kw.setdefault("canonical", "host")
        kw.setdefault("config_path", str(self.config))
        return projects.create_project(name, **kw)

    def _projects_of(self, user="worker"):
        users = yaml.safe_load(self.config.read_text())["agent"][
            "runner"
        ]["agent_users"]
        return (users.get(user) or {}).get("projects") or {}

    def _seed_remote(self, name="remote-src") -> Path:
        """A real source repo (one commit on main) to clone from."""
        src = self.dir / name
        src.mkdir()
        _git(src, "init", "-q", "-b", "main")
        (src / "file.txt").write_text("hello\n")
        _git(src, "add", "file.txt")
        _git(
            src, "-c", "user.email=t@t", "-c", "user.name=t",
            "commit", "-qm", "init",
        )
        return src

    def test_repos_root_resolves_from_config(self):
        out = self._create("foo")
        repo = self.repos_root / "foo"
        self.assertEqual(out["repo"], str(repo))
        self.assertTrue((repo / ".git").is_dir())
        self.assertEqual(self._projects_of()["foo"]["repo"], str(repo))

    def test_mint_seeds_skeleton_and_hardens(self):
        self._create("foo")
        repo = self.repos_root / "foo"
        # skeleton/.gitignore + the default README (script seeds it
        # even with SEED_FILES set, since no pair provides one).
        ignore = (repo / ".gitignore").read_text().splitlines()
        self.assertIn(".blue_agent/", ignore)
        self.assertIn(".plans-history/", ignore)
        # .plans/ must stay unignored — branch-close archive-commits it.
        self.assertNotIn(".plans/", ignore)
        self.assertEqual((repo / "README.md").read_text(), "# foo\n")
        self.assertEqual(
            _git(repo, "config", "--get", "receive.denyNonFastForwards"),
            "true",
        )
        self.assertEqual(
            _git(repo, "config", "--get", "receive.denyDeletes"), "true"
        )
        self.assertEqual(
            _git(repo, "config", "--get", "receive.denyCurrentBranch"),
            "refuse",
        )

    def test_import_by_url_clones_and_registers(self):
        src = self._seed_remote()
        out = self._create("foo", repo_url=str(src))
        repo = self.repos_root / "foo"
        self.assertTrue(out["imported"])
        self.assertEqual(out["remote"], str(src))
        self.assertEqual((repo / "file.txt").read_text(), "hello\n")
        self.assertEqual(
            _git(repo, "remote", "get-url", "origin"), str(src)
        )
        self.assertEqual(
            _git(repo, "config", "--get", "receive.denyNonFastForwards"),
            "true",
        )
        self.assertEqual(self._projects_of()["foo"]["repo"], str(repo))

    def test_import_unborn_source_gets_bootstrap_commit(self):
        empty = self.dir / "empty-src"
        empty.mkdir()
        _git(empty, "init", "-q", "-b", "main")
        out = self._create("foo", repo_url=str(empty))
        repo = self.repos_root / "foo"
        self.assertTrue((repo / ".git").is_dir())
        self.assertEqual(
            _git(repo, "log", "-1", "--format=%s"),
            "Initialize repository",
        )
        self.assertEqual(out["repo"], str(repo))

    def test_github_without_identity_refuses_before_fs(self):
        with self.assertRaisesRegex(projects.BsecError, "github.*config"):
            self._create("foo", github=True)
        self.assertFalse((self.repos_root / "foo").exists())
        self.assertNotIn("foo", self._projects_of())

    def test_github_without_creation_path_refuses(self):
        cfg = self.config.read_text().replace(
            "  runner:",
            "    github:\n      user: \"sec-bot\"\n  runner:",
        )
        self.config.write_text(cfg)
        env = {k: v for k, v in os.environ.items()
               if k != projects.GITHUB_TOKEN_ENV}
        with mock.patch.object(
            projects.shutil, "which", return_value=None
        ), mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(
                projects.BsecError, "no way to create"
            ):
                self._create("foo", github=True)
        self.assertFalse((self.repos_root / "foo").exists())
        self.assertNotIn("foo", self._projects_of())

    def test_github_remote_created_and_pushed(self):
        cfg = self.config.read_text().replace(
            "  runner:",
            "    github:\n      user: \"sec-bot\"\n"
            "      token_file: \"{0}\"\n"
            "      ssh_key: \"{1}\"\n  runner:".format(
                self.dir / "gh.token", self.dir / "id_key"
            ),
        )
        self.config.write_text(cfg)
        (self.dir / "gh.token").write_text("pat-xyz\n")
        pushed = []
        real_sh = projects.sh

        def fake_sh(cmd, **kw):
            if "push" in cmd:
                pushed.append((cmd, kw))
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_sh(cmd, **kw)

        with mock.patch.object(
            projects,
            "_github_create_remote",
            return_value="git@github.com:sec-bot/foo.git",
        ), mock.patch.object(projects, "sh", side_effect=fake_sh):
            out = self._create("foo", github=True)
        repo = self.repos_root / "foo"
        self.assertEqual(out["remote"], "git@github.com:sec-bot/foo.git")
        self.assertEqual(
            _git(repo, "remote", "get-url", "origin"),
            "git@github.com:sec-bot/foo.git",
        )
        self.assertEqual(len(pushed), 1)
        cmd, kw = pushed[0]
        self.assertIn("origin", cmd)
        self.assertIn("main", cmd)
        # The secretary's ssh identity rides the push env.
        self.assertIn(
            str(self.dir / "id_key"),
            kw["env"]["GIT_SSH_COMMAND"],
        )

    def test_create_result_shape(self):
        out = self._create("foo")
        self.assertEqual(out["name"], "foo")
        self.assertEqual(out["agent_user"], "worker")
        self.assertFalse(out["imported"])
        self.assertIsNone(out["remote"])
        self.assertTrue(out["registered"])
        self.assertEqual(out["warnings"], [])


class CreateProjectGitserverTest(CreateProjectTest.__base__):
    """``canonical="gitserver"`` — minted in a temp dir, pushed to the
    store (a fake bare dir standing in for /srv/git), registered as the
    store URL per the agent user's runtime; plus ``template`` seeds."""

    CONFIG_TPL = """\
agent:
  projects:
    repos_root: "{root}"
    skeleton: "{skel}"
  runner:
    agent_users:
      worker:
        path: "~/projects"
      worker2:
        runtime: docker
        path: "~/projects"
"""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)
        self.repos_root = self.dir / "sources"
        self.store = self.dir / "store"
        self.store.mkdir()
        self.skel = self.dir / "skeletons"
        for tpl, body in (("pages-vue", "vue\n"), ("python-cli", "py\n")):
            (self.skel / tpl).mkdir(parents=True)
            (self.skel / tpl / "TEMPLATE").write_text(body)
        (self.skel / "ROOT").write_text("root\n")
        self.config = self.dir / "agent_config.yaml"
        self.config.write_text(
            self.CONFIG_TPL.replace("{root}", str(self.repos_root))
            .replace("{skel}", str(self.skel))
        )
        self.minted_in: list[Path] = []
        from bsec import docker, gitserver

        def fake_seed(project, source):
            self.minted_in.append(Path(source))
            bare = self.store / f"{project}.git"
            _git(self.dir, "init", "-q", "--bare", "-b", "main", str(bare))
            for k, v in gitserver.STORE_DENY_CONFIG.items():
                _git(bare, "config", k, v)
            _git(Path(source), "push", "-q", str(bare), "--all")
            return f"ssh://git@127.0.0.1:2222/{project}.git"

        def fake_init(project, branch):
            # The blue-gitserver-init verb: create when missing,
            # re-assert the deny matrix either way.
            bare = self.store / f"{project}.git"
            status = "exists" if bare.is_dir() else "created"
            if status == "created":
                _git(self.dir, "init", "-q", "--bare", "-b", branch,
                     str(bare))
            for k, v in gitserver.STORE_DENY_CONFIG.items():
                _git(bare, "config", k, v)
            return status

        real_refs = gitserver.remote_refs

        def fake_refs(repo):
            # Route the URL's <name>.git at the fake store dir — the
            # real remote_refs accepts local paths.
            return real_refs(str(self.store / repo.rsplit("/", 1)[-1]))

        for target, kw in (
            ("require_gitserver", {"return_value": None}),
            ("_gitserver_port", {"return_value": 2222}),
            ("seed_store_repo", {"side_effect": fake_seed}),
            ("store_has_repo", {
                "side_effect": lambda p: (self.store / f"{p}.git").exists()
            }),
        ):
            patcher = mock.patch.object(docker, target, **kw)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, kw in (
            ("init_store_repo", {"side_effect": fake_init}),
            ("remote_refs", {"side_effect": fake_refs}),
        ):
            patcher = mock.patch.object(gitserver, target, **kw)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(
            gitserver, "_remotes_file",
            return_value=self.dir / "remotes.yaml",
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _create(self, name="foo", **kw):
        kw.setdefault("config_path", str(self.config))
        with contextlib.redirect_stdout(io.StringIO()):
            return projects.create_project(name, **kw)

    def _projects_of(self, user="worker"):
        users = yaml.safe_load(self.config.read_text())["agent"][
            "runner"
        ]["agent_users"]
        return (users.get(user) or {}).get("projects") or {}

    def test_host_user_gets_loopback_url_and_no_host_dir(self):
        out = self._create("foo", canonical="gitserver")
        url = "ssh://git@127.0.0.1:2222/foo.git"
        self.assertEqual(out["repo"], url)
        self.assertEqual(out["canonical"], "gitserver")
        self.assertIsNone(out["remote"])
        self.assertEqual(self._projects_of()["foo"]["repo"], url)
        self.assertFalse((self.repos_root / "foo").exists())
        # minted in a temp dir that is gone afterwards
        self.assertEqual(len(self.minted_in), 1)
        self.assertFalse(self.minted_in[0].exists())
        bare = self.store / "foo.git"
        self.assertEqual(
            _git(bare, "log", "-1", "--format=%s", "main"), "Initial commit"
        )
        self.assertEqual(
            _git(bare, "config", "--get", "receive.denyDeletes"), "true"
        )

    def test_docker_user_gets_gateway_url(self):
        out = self._create("foo", canonical="gitserver", user="worker2")
        self.assertEqual(
            out["repo"], "ssh://git@host.docker.internal:2222/foo.git"
        )
        self.assertEqual(
            self._projects_of("worker2")["foo"]["repo"],
            "ssh://git@host.docker.internal:2222/foo.git",
        )

    def test_existing_store_repo_refuses_before_config(self):
        _git(self.dir, "init", "-q", "--bare", str(self.store / "foo.git"))
        with self.assertRaisesRegex(
            projects.BsecError, "already has.*--adopt"
        ):
            self._create("foo", canonical="gitserver")
        self.assertNotIn("foo", self._projects_of())

    # -- adoption -----------------------------------------------------

    def _seed_store(self, name="foo", branch="main") -> Path:
        """Pre-seed ``<name>.git`` on the fake store with one commit —
        stands in for a repo pushed by hand or by another env."""
        src = self._import_src(name=f"{name}-src")
        bare = self.store / f"{name}.git"
        _git(self.dir, "init", "-q", "--bare", "-b", branch, str(bare))
        _git(src, "push", "-q", str(bare),
             f"refs/heads/main:refs/heads/{branch}")
        return bare

    def test_adopt_registers_existing_store_repo(self):
        bare = self._seed_store()
        # An unhardened pre-existing repo proves adoption re-asserts
        # the deny matrix through the init wire verb.
        _git(bare, "config", "receive.denyDeletes", "false")
        out = self._create("foo", canonical="gitserver", adopt=True)
        url = "ssh://git@127.0.0.1:2222/foo.git"
        self.assertEqual(out["repo"], url)
        self.assertTrue(out["adopted"])
        self.assertFalse(out["imported"])
        self.assertIsNone(out["remote"])
        self.assertFalse(out["upstream_recorded"])
        self.assertEqual(self._projects_of()["foo"]["repo"], url)
        self.assertEqual(
            _git(bare, "config", "--get", "receive.denyDeletes"), "true"
        )
        self.assertEqual(
            _git(bare, "config", "--get", "receive.denyNonFastForwards"),
            "true",
        )
        # nothing minted/cloned/pushed — the repo's own commit stands
        self.assertEqual(
            _git(bare, "log", "-1", "--format=%s", "main"), "init"
        )
        self.assertEqual(self.minted_in, [])
        self.assertFalse((self.repos_root / "foo").exists())

    def test_adopt_docker_user_gets_gateway_url(self):
        self._seed_store()
        out = self._create(
            "foo", canonical="gitserver", user="worker2", adopt=True
        )
        self.assertEqual(
            out["repo"], "ssh://git@host.docker.internal:2222/foo.git"
        )
        self.assertEqual(
            self._projects_of("worker2")["foo"]["repo"],
            "ssh://git@host.docker.internal:2222/foo.git",
        )

    def test_adopt_missing_repo_refuses_without_creating(self):
        with self.assertRaisesRegex(
            projects.BsecError, "nothing to adopt"
        ):
            self._create("foo", canonical="gitserver", adopt=True)
        self.assertFalse((self.store / "foo.git").exists())
        self.assertNotIn("foo", self._projects_of())

    def test_adopt_repo_without_main_refuses(self):
        self._seed_store(branch="dev")
        with self.assertRaisesRegex(
            projects.BsecError, "no main branch"
        ):
            self._create("foo", canonical="gitserver", adopt=True)
        self.assertNotIn("foo", self._projects_of())

    def test_adopt_rejects_combinations(self):
        for kw, needle in (
            ({"repo_url": "/x"}, "repo_url"),
            ({"template": "pages-vue"}, "template"),
            ({"github": True}, "github"),
            ({"canonical": "host"}, "gitserver"),
        ):
            with self.assertRaisesRegex(projects.BsecError, needle):
                self._create("foo", adopt=True, **kw)
            self.assertNotIn("foo", self._projects_of())
        self.assertFalse((self.store / "foo.git").exists())

    def test_gitserver_is_the_default_canonical(self):
        out = self._create("foo")
        self.assertEqual(out["canonical"], "gitserver")
        self.assertEqual(out["repo"], "ssh://git@127.0.0.1:2222/foo.git")
        self.assertTrue((self.store / "foo.git").is_dir())
        self.assertFalse((self.repos_root / "foo").exists())

    def _import_src(self, name="remote-src", commit=True) -> Path:
        src = self.dir / name
        src.mkdir()
        _git(src, "init", "-q", "-b", "main")
        if commit:
            (src / "file.txt").write_text("hello\n")
            _git(src, "add", "file.txt")
            _git(
                src, "-c", "user.email=t@t", "-c", "user.name=t",
                "commit", "-qm", "init",
            )
        return src

    def test_repo_url_import_seeds_the_store(self):
        src = self._import_src()
        out = self._create("foo", canonical="gitserver", repo_url=str(src))
        self.assertTrue(out["imported"])
        self.assertEqual(out["remote"], str(src))
        self.assertFalse(out["upstream_recorded"])  # not a github URL
        bare = self.store / "foo.git"
        self.assertEqual(
            _git(bare, "log", "-1", "--format=%s", "main"), "init"
        )
        # the import temp dir is gone — nothing under repos_root
        self.assertFalse((self.repos_root / "foo").exists())

    def test_repo_url_github_import_records_mirror_upstream(self):
        src = self._import_src()
        url = "git@github.com:sec-bot/foo.git"
        clone_calls = []
        real_sh = projects.sh

        def fake_sh(cmd, **kw):
            if cmd[:2] == ["git", "clone"]:
                clone_calls.append(cmd)
                cmd = ["git", "clone", "--quiet", str(src), cmd[-1]]
            return real_sh(cmd, **kw)

        with mock.patch.object(projects, "sh", side_effect=fake_sh):
            out = self._create(
                "foo", canonical="gitserver", repo_url=url
            )
        self.assertEqual(clone_calls[0][-2], url)
        self.assertEqual(out["remote"], url)
        self.assertTrue(out["upstream_recorded"])
        remotes = yaml.safe_load((self.dir / "remotes.yaml").read_text())
        self.assertEqual(remotes["projects"]["foo"], url)

    def test_repo_url_import_unborn_source_gets_bootstrap_commit(self):
        src = self._import_src(commit=False)
        out = self._create("foo", canonical="gitserver", repo_url=str(src))
        self.assertTrue(out["imported"])
        bare = self.store / "foo.git"
        self.assertEqual(
            _git(bare, "log", "-1", "--format=%s", "main"),
            "Initialize repository",
        )

    def test_repo_url_import_docker_user_gets_gateway_url(self):
        src = self._import_src()
        out = self._create(
            "foo", canonical="gitserver", user="worker2", repo_url=str(src)
        )
        self.assertEqual(
            out["repo"], "ssh://git@host.docker.internal:2222/foo.git"
        )

    # -- empty mint + late import --------------------------------------

    def test_empty_creates_unborn_store_repo(self):
        out = self._create("foo", canonical="gitserver", empty=True)
        url = "ssh://git@127.0.0.1:2222/foo.git"
        self.assertTrue(out["empty"])
        self.assertFalse(out["imported"])
        self.assertFalse(out["adopted"])
        self.assertIsNone(out["remote"])
        self.assertEqual(out["repo"], url)
        self.assertEqual(self._projects_of()["foo"]["repo"], url)
        bare = self.store / "foo.git"
        self.assertTrue(bare.is_dir())
        # Truly empty — HEAD aims at main but no commit exists;
        # nothing was minted or pushed.
        self.assertEqual(
            _git(bare, "symbolic-ref", "--short", "HEAD"), "main"
        )
        self.assertEqual(_git(bare, "branch", "--list"), "")
        self.assertEqual(self.minted_in, [])
        self.assertFalse((self.repos_root / "foo").exists())
        self.assertEqual(
            _git(bare, "config", "--get", "receive.denyDeletes"), "true"
        )
        self.assertEqual(
            _git(bare, "config", "--get", "receive.denyNonFastForwards"),
            "true",
        )

    def test_empty_refuses_combinations(self):
        for kw, needle in (
            ({"repo_url": "/x"}, "repo_url"),
            ({"template": "pages-vue"}, "template"),
            ({"adopt": True}, "adopt"),
            ({"canonical": "host"}, "gitserver"),
        ):
            with self.assertRaisesRegex(projects.BsecError, needle):
                self._create("foo", empty=True, **kw)
            self.assertNotIn("foo", self._projects_of())
        self.assertFalse((self.store / "foo.git").exists())

    def test_empty_with_github_records_empty_remote(self):
        cfg = self.config.read_text().replace(
            "  runner:",
            "    github:\n      user: \"sec-bot\"\n"
            "      token_file: \"{0}\"\n  runner:".format(
                self.dir / "gh.token"
            ),
        )
        self.config.write_text(cfg)
        (self.dir / "gh.token").write_text("pat-xyz\n")
        with mock.patch.object(
            projects,
            "_github_create_remote",
            return_value="git@github.com:sec-bot/foo.git",
        ) as create:
            out = self._create(
                "foo", canonical="gitserver", empty=True, github=True
            )
        create.assert_called_once()
        self.assertEqual(out["remote"], "git@github.com:sec-bot/foo.git")
        self.assertTrue(out["upstream_recorded"])
        remotes = yaml.safe_load((self.dir / "remotes.yaml").read_text())
        self.assertEqual(
            remotes["projects"]["foo"], "git@github.com:sec-bot/foo.git"
        )
        # The remote is born empty too — nothing was pushed anywhere.
        self.assertEqual(
            _git(self.store / "foo.git", "branch", "--list"), ""
        )

    def test_late_import_lands_on_empty_project(self):
        self._create("foo", canonical="gitserver", empty=True)
        src = self._import_src()
        out = self._create(
            "foo", canonical="gitserver", repo_url=str(src)
        )
        url = "ssh://git@127.0.0.1:2222/foo.git"
        self.assertTrue(out["imported"])
        self.assertFalse(out["empty"])
        self.assertEqual(out["repo"], url)
        self.assertEqual(out["remote"], str(src))
        # History lands without merges — the remote's own tip is
        # the store's main.
        bare = self.store / "foo.git"
        self.assertEqual(
            _git(bare, "log", "-1", "--format=%s", "main"), "init"
        )
        self.assertEqual(_git(src, "rev-parse", "main"),
                         _git(bare, "rev-parse", "main"))
        # The registration is untouched.
        self.assertEqual(self._projects_of()["foo"]["repo"], url)

    def test_late_import_records_github_upstream(self):
        self._create("foo", canonical="gitserver", empty=True)
        src = self._import_src()
        url = "git@github.com:sec-bot/foo.git"
        real_sh = projects.sh

        def fake_sh(cmd, **kw):
            if cmd[:2] == ["git", "clone"]:
                cmd = ["git", "clone", "--quiet", str(src), cmd[-1]]
            return real_sh(cmd, **kw)

        with mock.patch.object(projects, "sh", side_effect=fake_sh):
            out = self._create(
                "foo", canonical="gitserver", repo_url=url
            )
        self.assertTrue(out["upstream_recorded"])
        remotes = yaml.safe_load((self.dir / "remotes.yaml").read_text())
        self.assertEqual(remotes["projects"]["foo"], url)

    def test_late_import_refuses_seeded_project(self):
        self._create("foo", canonical="gitserver")  # normal seed commit
        src = self._import_src()
        with self.assertRaisesRegex(
            projects.BsecError, "already exists.*commits"
        ):
            self._create("foo", canonical="gitserver", repo_url=str(src))

    def test_late_import_refuses_non_store_registration(self):
        self._create("foo", canonical="host")
        src = self._import_src()
        with self.assertRaisesRegex(projects.BsecError, "already exists"):
            self._create(
                "foo", canonical="gitserver", repo_url=str(src)
            )

    def test_late_import_refuses_missing_store_repo(self):
        self._create("foo", canonical="gitserver", empty=True)
        shutil.rmtree(self.store / "foo.git")
        with self.assertRaisesRegex(projects.BsecError, "has no foo"):
            self._create(
                "foo", canonical="gitserver",
                repo_url=str(self._import_src()),
            )

    def test_repo_path_with_gitserver_refuses(self):
        with self.assertRaisesRegex(projects.BsecError, "repo_path"):
            self._create(
                "foo", canonical="gitserver", repo_path=str(self.dir / "x")
            )

    def test_invalid_canonical_refuses(self):
        with self.assertRaisesRegex(projects.BsecError, "canonical"):
            self._create("foo", canonical="cloud")

    def test_github_records_mirror_remote_without_push(self):
        cfg = self.config.read_text().replace(
            "  runner:",
            "    github:\n      user: \"sec-bot\"\n"
            "      token_file: \"{0}\"\n  runner:".format(
                self.dir / "gh.token"
            ),
        )
        self.config.write_text(cfg)
        (self.dir / "gh.token").write_text("pat-xyz\n")
        with mock.patch.object(
            projects,
            "_github_create_remote",
            return_value="git@github.com:sec-bot/foo.git",
        ) as create:
            out = self._create("foo", canonical="gitserver", github=True)
        create.assert_called_once()
        self.assertEqual(out["remote"], "git@github.com:sec-bot/foo.git")
        remotes = yaml.safe_load((self.dir / "remotes.yaml").read_text())
        self.assertEqual(
            remotes["projects"]["foo"], "git@github.com:sec-bot/foo.git"
        )

    def test_template_selects_subdir(self):
        self._create("foo", canonical="gitserver", template="pages-vue")
        bare = self.store / "foo.git"
        files = _git(bare, "ls-tree", "--name-only", "main").split()
        self.assertIn("TEMPLATE", files)
        self.assertNotIn("ROOT", files)
        self.assertEqual(_git(bare, "show", "main:TEMPLATE"), "vue")

    def test_template_on_host_flow(self):
        out = self._create("foo", canonical="host", template="python-cli")
        repo = Path(out["repo"])
        self.assertEqual((repo / "TEMPLATE").read_text(), "py\n")
        self.assertFalse((repo / "ROOT").exists())

    def test_no_template_seeds_root(self):
        out = self._create("foo", canonical="host")
        self.assertTrue((Path(out["repo"]) / "ROOT").is_file())

    def test_unknown_template_refuses_listing_available(self):
        with self.assertRaisesRegex(
            projects.BsecError, "pages-vue, python-cli"
        ):
            self._create("foo", template="nope")
        self.assertNotIn("foo", self._projects_of())
        self.assertFalse((self.repos_root / "foo").exists())

    def test_cli_add_reports_store_repo(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(
            projects, "user_exists", return_value=True
        ):
            projects.cmd_project_add(
                "foo", config_path=str(self.config), canonical="gitserver"
            )
        text = out.getvalue()
        self.assertIn("store repo ready: ssh://git@127.0.0.1:2222/foo.git", text)
        self.assertIn("bsec gitserver remote foo <url>", text)

    def test_template_traversal_refuses(self):
        with self.assertRaisesRegex(projects.BsecError, "invalid template"):
            self._create("foo", template="../x")

    def test_cli_add_passes_adopt(self):
        from typer.testing import CliRunner

        from bsec import cli

        with mock.patch.object(projects, "cmd_project_add") as add:
            result = CliRunner().invoke(
                cli.app,
                ["project", "add", "foo", "--adopt",
                 "--config", str(self.config)],
            )
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIs(add.call_args.kwargs["adopt"], True)
            result = CliRunner().invoke(
                cli.app,
                ["project", "add", "foo",
                 "--config", str(self.config)],
            )
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIs(add.call_args.kwargs["adopt"], False)

    def test_cli_add_passes_empty(self):
        from typer.testing import CliRunner

        from bsec import cli

        with mock.patch.object(projects, "cmd_project_add") as add:
            result = CliRunner().invoke(
                cli.app,
                ["project", "add", "foo", "--empty",
                 "--config", str(self.config)],
            )
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIs(add.call_args.kwargs["empty"], True)
            result = CliRunner().invoke(
                cli.app,
                ["project", "add", "foo",
                 "--config", str(self.config)],
            )
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIs(add.call_args.kwargs["empty"], False)


class GithubTokenResolutionTest(unittest.TestCase):
    """PAT resolution: token_file > $GITHUB_TOKEN (the director's
    keeper named secret) > "" (authed `gh`)."""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tf = Path(td.name) / "gh.token"

    def _env(self, token=None):
        env = {k: v for k, v in os.environ.items()
               if k != projects.GITHUB_TOKEN_ENV}
        if token is not None:
            env[projects.GITHUB_TOKEN_ENV] = token
        return mock.patch.dict(os.environ, env, clear=True)

    def test_token_file_wins_over_env(self):
        self.tf.write_text("from-file\n")
        with self._env("from-env"):
            self.assertEqual(
                projects._github_token({"token_file": str(self.tf)}),
                "from-file",
            )

    def test_env_fallback_when_no_token_file(self):
        with self._env(" from-env \n"):
            self.assertEqual(projects._github_token({}), "from-env")

    def test_nothing_resolves_empty(self):
        with self._env():
            self.assertEqual(projects._github_token({}), "")

    def test_unreadable_token_file_still_raises_despite_env(self):
        with self._env("from-env"):
            with self.assertRaisesRegex(projects.BsecError, "unreadable"):
                projects._github_token({"token_file": str(self.tf)})

    def test_probe_accepts_env_token_without_gh(self):
        with self._env("from-env"), mock.patch.object(
            projects.shutil, "which", return_value=None
        ):
            projects._github_probe({"user": "sec-bot"})

    def test_create_remote_uses_env_token_over_gh(self):
        with self._env("from-env"), mock.patch.object(
            projects, "_github_create_via_api", return_value="ssh-url"
        ) as api, mock.patch.object(projects, "sh") as sh:
            self.assertEqual(
                projects._github_create_remote(
                    {"user": "sec-bot"}, "foo", "private"
                ),
                "ssh-url",
            )
        self.assertEqual(api.call_args.args[-1], "from-env")
        sh.assert_not_called()


class GithubEnvOverridesTest(unittest.TestCase):
    """BLUE_GITHUB_* env vars overlay `agent.projects.github` — the
    per-env switch that repoints the secretary's GitHub identity at a
    scratch account without editing agent_config.yaml."""

    BASE_CFG = {"agent": {"projects": {"github": {
        "user": "sec-bot", "owner": "sec-org",
        "ssh_key": "~/.ssh/k", "token_file": "/t", "host": "ghe.example",
    }}}}

    def _env(self, **vars):
        env = {k: v for k, v in os.environ.items()
               if k not in projects.GITHUB_ENV_OVERRIDES}
        env.update(vars)
        return mock.patch.dict(os.environ, env, clear=True)

    def test_no_env_returns_config_block(self):
        with self._env():
            self.assertEqual(
                projects._github_cfg(self.BASE_CFG),
                self.BASE_CFG["agent"]["projects"]["github"],
            )

    def test_env_overrides_each_key(self):
        with self._env(
            BLUE_GITHUB_USER="ci-bot",
            BLUE_GITHUB_OWNER="ci-org",
            BLUE_GITHUB_SSH_KEY="/ci/key",
            BLUE_GITHUB_TOKEN_FILE="/ci/token",
            BLUE_GITHUB_HOST="github.example",
        ):
            self.assertEqual(
                projects._github_cfg(self.BASE_CFG),
                {"user": "ci-bot", "owner": "ci-org",
                 "ssh_key": "/ci/key", "token_file": "/ci/token",
                 "host": "github.example"},
            )

    def test_empty_and_unset_vars_keep_config(self):
        """A set-but-empty var does NOT clear the config value."""
        with self._env(BLUE_GITHUB_OWNER="", BLUE_GITHUB_USER="  "):
            gh = projects._github_cfg(self.BASE_CFG)
        self.assertEqual(gh["user"], "sec-bot")
        self.assertEqual(gh["owner"], "sec-org")

    def test_env_overrides_apply_on_empty_config(self):
        with self._env(BLUE_GITHUB_USER="ci-bot"):
            gh = projects._github_cfg({})
        self.assertEqual(projects._github_owner(gh), "ci-bot")

    def test_owner_falls_back_to_overridden_user(self):
        """`owner` defaults to `user` — overriding only the user
        moves the owner too."""
        cfg = {"agent": {"projects": {"github": {"user": "sec-bot"}}}}
        with self._env(BLUE_GITHUB_USER="ci-bot"):
            gh = projects._github_cfg(cfg)
        self.assertEqual(projects._github_owner(gh), "ci-bot")


class ProjectCreateToolTest(unittest.TestCase):
    """The secretary's ``project_create`` tool delegates to
    bsec.projects.create_project against the resolved
    agent_config.yaml and maps BsecError onto {"error": ...}."""

    def _secretary(self, tmp: Path):
        from bluedirector.conversation import Conversation
        from bluedirector.events import EventBus
        from bluedirector.sessions import SessionStore
        from tests.blue_fakes import make_echo_secretary

        cfg = {"agent": {"plans_dir": "plans"}}
        sec, _ = make_echo_secretary(
            cfg,
            EventBus(),
            Conversation(),
            mock.MagicMock(),
            tmp,
            SessionStore(tmp / "conversations"),
        )
        return sec

    def test_tool_passes_args_and_returns_result(self):
        with tempfile.TemporaryDirectory() as td:
            sec = self._secretary(Path(td))
            self.addCleanup(sec.close)
            with mock.patch(
                "bsec.projects.create_project",
                return_value={"name": "x", "registered": True},
            ) as cp:
                out = sec._tool_project_create(
                    "x", agent_user="work", repo_url="git@h:o/r.git",
                    github="false", visibility="public",
                )
            self.assertEqual(out, {"name": "x", "registered": True})
            cp.assert_called_once()
            name, = cp.call_args.args
            self.assertEqual(name, "x")
            kw = cp.call_args.kwargs
            self.assertEqual(kw["user"], "work")
            self.assertEqual(kw["repo_url"], "git@h:o/r.git")
            self.assertIs(kw["github"], False)
            self.assertEqual(kw["visibility"], "public")
            self.assertEqual(kw["canonical"], "gitserver")
            self.assertIsNone(kw["template"])
            self.assertTrue(kw["config_path"].endswith("agent_config.yaml"))

    def test_tool_defaults_github_false(self):
        """github is opt-in — a bare call mints gitserver-only."""
        with tempfile.TemporaryDirectory() as td:
            sec = self._secretary(Path(td))
            self.addCleanup(sec.close)
            with mock.patch(
                "bsec.projects.create_project", return_value={}
            ) as cp:
                sec._tool_project_create("x")
            self.assertIs(cp.call_args.kwargs["github"], False)
            self.assertIs(cp.call_args.kwargs["adopt"], False)

    def test_tool_passes_adopt_and_explicit_github(self):
        with tempfile.TemporaryDirectory() as td:
            sec = self._secretary(Path(td))
            self.addCleanup(sec.close)
            with mock.patch(
                "bsec.projects.create_project", return_value={}
            ) as cp:
                sec._tool_project_create("x", adopt="true")
            kw = cp.call_args.kwargs
            self.assertIs(kw["adopt"], True)
            self.assertIs(kw["github"], False)
            # an explicit github=true still reaches create_project
            # (which refuses the adopt+github combination)
            with mock.patch(
                "bsec.projects.create_project", return_value={}
            ) as cp:
                sec._tool_project_create("x", adopt="true", github="true")
            self.assertIs(cp.call_args.kwargs["github"], True)

    def test_tool_passes_canonical_and_template(self):
        with tempfile.TemporaryDirectory() as td:
            sec = self._secretary(Path(td))
            self.addCleanup(sec.close)
            with mock.patch(
                "bsec.projects.create_project", return_value={}
            ) as cp:
                sec._tool_project_create(
                    "x", canonical="gitserver", template="pages-vue"
                )
            kw = cp.call_args.kwargs
            self.assertEqual(kw["canonical"], "gitserver")
            self.assertEqual(kw["template"], "pages-vue")

    def test_tool_passes_empty(self):
        with tempfile.TemporaryDirectory() as td:
            sec = self._secretary(Path(td))
            self.addCleanup(sec.close)
            with mock.patch(
                "bsec.projects.create_project", return_value={}
            ) as cp:
                sec._tool_project_create("x", empty="true")
            self.assertIs(cp.call_args.kwargs["empty"], True)
            with mock.patch(
                "bsec.projects.create_project", return_value={}
            ) as cp:
                sec._tool_project_create("x")
            self.assertIs(cp.call_args.kwargs["empty"], False)

    def test_mirror_tool_wraps_cmd_mirror(self):
        with tempfile.TemporaryDirectory() as td:
            sec = self._secretary(Path(td))
            self.addCleanup(sec.close)
            with mock.patch(
                "bsec.gitserver._load_remotes",
                return_value={"a": "git@github.com:o/a.git",
                              "b": "git@github.com:o/b.git"},
            ), mock.patch("bsec.gitserver.cmd_mirror") as cm:
                out = sec._tool_gitserver_mirror("a")
                self.assertEqual(cm.call_args.args, ("a",))
                self.assertTrue(
                    cm.call_args.kwargs["config_path"].endswith(
                        "agent_config.yaml"
                    )
                )
                self.assertEqual(
                    out,
                    {"ok": True,
                     "mirrored": {"a": "git@github.com:o/a.git"}},
                )
                out = sec._tool_gitserver_mirror()
                self.assertIsNone(cm.call_args.args[0])
                self.assertEqual(set(out["mirrored"]), {"a", "b"})

    def test_mirror_tool_maps_bsec_error(self):
        with tempfile.TemporaryDirectory() as td:
            sec = self._secretary(Path(td))
            self.addCleanup(sec.close)
            with mock.patch(
                "bsec.gitserver.cmd_mirror",
                side_effect=projects.BsecError("no remotes recorded"),
            ):
                out = sec._tool_gitserver_mirror()
            self.assertEqual(out, {"error": "no remotes recorded"})

    def test_tool_maps_bsec_error(self):
        with tempfile.TemporaryDirectory() as td:
            sec = self._secretary(Path(td))
            self.addCleanup(sec.close)
            with mock.patch(
                "bsec.projects.create_project",
                side_effect=projects.BsecError("nope"),
            ):
                out = sec._tool_project_create("x")
            self.assertEqual(out, {"error": "nope"})


if __name__ == "__main__":
    unittest.main()
