"""ProjectRegistry — projects_paths roots scanned one level deep.
AgentProjectsRegistry — projects declared under agent_users."""

import os
import tempfile
import unittest
from pathlib import Path

from bluedirector.projects import AgentProjectsRegistry, ProjectRegistry


class ProjectRegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root_a = self.base / "a"
        self.root_b = self.base / "b"
        for r in (self.root_a, self.root_b):
            r.mkdir()

    def test_lists_dirs_one_level_deep(self):
        (self.root_a / "alpha").mkdir()
        (self.root_a / "beta").mkdir()
        (self.root_a / "nested" / "deep").mkdir(parents=True)
        reg = ProjectRegistry([self.root_a])
        names = reg.names()
        self.assertEqual(names, ["alpha", "beta", "nested"])
        # deeper levels are NOT projects
        self.assertNotIn("deep", names)

    def test_multiple_roots_merge(self):
        (self.root_a / "alpha").mkdir()
        (self.root_b / "beta").mkdir()
        reg = ProjectRegistry([self.root_a, self.root_b])
        self.assertEqual(reg.names(), ["alpha", "beta"])

    def test_skips_hidden_files_and_non_dirs(self):
        (self.root_a / ".hidden").mkdir()
        (self.root_a / "visible").mkdir()
        (self.root_a / "loose.txt").write_text("x")
        reg = ProjectRegistry([self.root_a])
        self.assertEqual(reg.names(), ["visible"])

    def test_missing_root_is_skipped(self):
        reg = ProjectRegistry([self.base / "nope", self.root_a])
        (self.root_a / "alpha").mkdir()
        self.assertEqual(reg.names(), ["alpha"])

    def test_first_root_wins_on_collision(self):
        (self.root_a / "same").mkdir()
        (self.root_b / "same").mkdir()
        reg = ProjectRegistry([self.root_a, self.root_b])
        self.assertEqual(reg.names(), ["same"])
        self.assertEqual(
            reg.resolve("same"), (self.root_a / "same").resolve()
        )

    def test_symlinked_dir_is_a_project(self):
        real = self.base / "real-repo"
        real.mkdir()
        os.symlink(real, self.root_a / "linked")
        reg = ProjectRegistry([self.root_a])
        self.assertEqual(reg.names(), ["linked"])
        # resolves to the real path so journals land in the repo
        self.assertEqual(reg.resolve("linked"), real.resolve())

    def test_symlink_to_file_is_skipped(self):
        target = self.base / "file.txt"
        target.write_text("x")
        os.symlink(target, self.root_a / "linkfile")
        reg = ProjectRegistry([self.root_a])
        self.assertEqual(reg.names(), [])

    def test_resolve_rejects_traversal_and_unknown(self):
        (self.root_a / "alpha").mkdir()
        reg = ProjectRegistry([self.root_a])
        self.assertIsNone(reg.resolve("../etc"))
        self.assertIsNone(reg.resolve("alpha/../beta"))
        self.assertIsNone(reg.resolve("nope"))
        self.assertIsNone(reg.resolve(""))
        self.assertEqual(reg.resolve("alpha"), (self.root_a / "alpha").resolve())

    def test_tilde_expanded(self):
        proj = Path.home() / "bluedirector-test-proj"
        proj.mkdir(exist_ok=True)
        self.addCleanup(
            lambda: proj.rmdir() if proj.exists() else None
        )
        reg = ProjectRegistry(["~"])
        self.assertIn("bluedirector-test-proj", reg.names())
        self.assertEqual(
            reg.resolve("bluedirector-test-proj"), proj.resolve()
        )


class AgentProjectsRegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.homes = {
            "work": str(self.base / "work"),
            "worker": str(self.base / "worker"),
        }

    def _lookup(self, name):
        return self.homes.get(name)

    def test_lists_configured_projects_with_agent_user(self):
        reg = AgentProjectsRegistry(
            {
                "work": {
                    "path": "~/projects",
                    "projects": {
                        "myproj": {"repo": "https://example.com/r.git"},
                    },
                }
            },
            home_lookup=self._lookup,
        )
        self.assertEqual(reg.names(), ["myproj"])
        entry = reg.list()[0]
        self.assertEqual(entry["agent_user"], "work")
        self.assertEqual(entry["project"], "myproj")
        self.assertEqual(entry["repo"], "https://example.com/r.git")
        self.assertEqual(
            reg.resolve("myproj"),
            (Path(self.homes["work"]) / "projects" / "myproj").resolve(),
        )

    def test_projects_are_dispatchable_before_checkout_exists(self):
        # No dirs created on disk — config alone defines the project.
        reg = AgentProjectsRegistry(
            {
                "work": {
                    "path": "~/projects",
                    "projects": {"ghost": {"repo": "x"}},
                }
            },
            home_lookup=self._lookup,
        )
        self.assertEqual(reg.names(), ["ghost"])
        self.assertTrue(reg.resolve("ghost").name == "ghost")

    def test_absolute_user_path_used_as_is(self):
        reg = AgentProjectsRegistry(
            {
                "work": {
                    "path": str(self.base / "shared"),
                    "projects": {"p": {"repo": "x"}},
                }
            },
            home_lookup=self._lookup,
        )
        self.assertEqual(
            reg.resolve("p"),
            (self.base / "shared" / "p").resolve(),
        )

    def test_name_collision_across_users_gets_qualified_ref(self):
        reg = AgentProjectsRegistry(
            {
                "work": {
                    "path": "~/projects",
                    "projects": {"app": {"repo": "x"}},
                },
                "worker": {
                    "path": "~/projects",
                    "projects": {"app": {"repo": "y"}},
                },
            },
            home_lookup=self._lookup,
        )
        self.assertEqual(reg.names(), ["work/app", "worker/app"])
        self.assertEqual(
            reg.resolve("work/app"),
            (Path(self.homes["work"]) / "projects" / "app").resolve(),
        )
        self.assertIsNone(reg.resolve("app"))

    def test_user_without_home_is_skipped(self):
        reg = AgentProjectsRegistry(
            {
                "ghost": {
                    "path": "~/projects",
                    "projects": {"p": {"repo": "x"}},
                },
                "work": {
                    "path": "~/projects",
                    "projects": {"q": {"repo": "x"}},
                },
            },
            home_lookup=self._lookup,
        )
        self.assertEqual(reg.names(), ["q"])

    def test_resolve_rejects_traversal_and_unknown(self):
        reg = AgentProjectsRegistry(
            {
                "work": {
                    "path": "~/projects",
                    "projects": {"myproj": {"repo": "x"}},
                }
            },
            home_lookup=self._lookup,
        )
        self.assertIsNone(reg.resolve(""))
        self.assertIsNone(reg.resolve("/etc"))
        self.assertIsNone(reg.resolve("../x"))
        self.assertIsNone(reg.resolve("work/../x"))
        self.assertIsNone(reg.resolve("nope"))
        self.assertIsNone(reg.resolve("work/nope"))

    def test_qualified_ref_resolves_even_without_collision(self):
        reg = AgentProjectsRegistry(
            {
                "work": {
                    "path": "~/projects",
                    "projects": {"myproj": {"repo": "x"}},
                }
            },
            home_lookup=self._lookup,
        )
        self.assertEqual(
            reg.resolve("work/myproj"), reg.resolve("myproj")
        )
        self.assertIsNone(reg.resolve("worker/myproj"))


if __name__ == "__main__":
    unittest.main()
