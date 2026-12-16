"""Unit tests for blue-smart/scripts/gen_changelog.py.

Each test builds a throwaway git repo and runs the script as a subprocess,
asserting the merge/plan-only/mechanical filtering, newest-first order,
the 10-commit cap and the no-git failure mode baked into the Gradle build.

Run: uv run python -m unittest tests.test_gen_changelog -v
"""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "blue-smart" / "scripts" / "gen_changelog.py"


def run(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def commit(repo, files, message, allow_empty=False):
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    run(repo, "add", "-A")
    cmd = ["git", "-C", str(repo), "commit", "-m", message]
    if allow_empty:
        cmd.append("--allow-empty")
    subprocess.run(cmd, check=True, capture_output=True)


def changelog(repo):
    out = subprocess.run(
        ["python3", str(SCRIPT), "--repo", str(repo)],
        check=True, capture_output=True, text=True,
    ).stdout
    return json.loads(out)


class GenChangelogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        run(self.repo, "init", "-q")
        run(self.repo, "config", "user.email", "test@example.com")
        run(self.repo, "config", "user.name", "Test")

    def subjects(self, data):
        return [c["subject"] for c in data["commits"]]

    def test_reports_head_and_commit_fields(self):
        commit(self.repo, {"src/app.py": "x = 1\n"}, "feat: first change")
        data = changelog(self.repo)
        head = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        self.assertEqual(head, data["hash"])
        entry = data["commits"][0]
        self.assertEqual(head[:7], entry["hash"])
        self.assertEqual("feat: first change", entry["subject"])
        self.assertRegex(entry["date"], r"^\d{4}-\d{2}-\d{2}$")

    def test_filters_plan_only_and_mechanical_commits(self):
        commit(self.repo, {"src/app.py": "x = 1\n"}, "feat: real change")
        commit(self.repo, {".plans/p.md": "plan\n"}, "docs: archive plans")
        commit(self.repo, {".plans/p.md": "plan v2\n"}, "chore: remove archived plans")
        commit(self.repo, {"docs/plans/wip.md": "wip\n"}, "docs/plans: working notes")
        commit(self.repo, {"sub/.plans/q.md": "plan\n"}, "chore: plan-only under nested dir")
        commit(self.repo, {}, "chore: remove archived plans", allow_empty=True)
        commit(self.repo, {"src/app.py": "x = 2\n"}, "feat: second change")
        self.assertEqual(
            ["feat: second change", "feat: real change"], self.subjects(changelog(self.repo))
        )

    def test_plan_plus_code_commit_is_kept(self):
        commit(self.repo, {"src/app.py": "x = 1\n"}, "feat: base")
        commit(
            self.repo,
            {"src/app.py": "x = 2\n", ".plans/p.md": "plan\n"},
            "feat: change with a plan attached",
        )
        self.assertEqual(
            ["feat: change with a plan attached", "feat: base"],
            self.subjects(changelog(self.repo)),
        )

    def test_merge_commits_are_skipped(self):
        commit(self.repo, {"a.txt": "a\n"}, "feat: main work")
        run(self.repo, "checkout", "-qb", "side")
        commit(self.repo, {"b.txt": "b\n"}, "feat: side work")
        run(self.repo, "checkout", "-q", "-")
        run(self.repo, "merge", "--no-ff", "-m", "Merge branch 'side'", "side")
        self.assertNotIn("Merge branch 'side'", self.subjects(changelog(self.repo)))
        self.assertIn("feat: side work", self.subjects(changelog(self.repo)))

    def test_caps_at_ten_newest(self):
        for i in range(13):
            commit(self.repo, {"src/f%d.py" % i: "x = %d\n" % i}, "feat: change %d" % i)
        subjects = self.subjects(changelog(self.repo))
        self.assertEqual(10, len(subjects))
        self.assertEqual(
            ["feat: change %d" % i for i in reversed(range(3, 13))], subjects
        )

    def test_fails_without_git_repo(self):
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        proc = subprocess.run(
            ["python3", str(SCRIPT), "--repo", str(empty)],
            capture_output=True, text=True,
        )
        self.assertNotEqual(0, proc.returncode)
        self.assertEqual("", proc.stdout)


if __name__ == "__main__":
    unittest.main()
