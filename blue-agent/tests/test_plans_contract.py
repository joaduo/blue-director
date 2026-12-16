"""The `.plans/` contract end to end, at shell level: setup_plan drops
the plan into `.plans/` (agent-skel creates `.plans/` +
`.plans-history/` and migrates a legacy root `plans/`), `git
branch-commit` never stages plans, `git branch-close` archives them
in history, stashes them in `.plans-history/` and deletes them —
without touching the project's `.gitignore` on lifecycle checkouts.

Runs the real scripts against throwaway git repos; AGENT_USER is empty
so the group-perms blocks are skipped."""
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SETUP_PLAN = ROOT / "blue-agent" / "scripts" / "setup_plan.sh"
UTILS = ROOT / "blue-utils" / "scripts"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
}


def sh(*a, cwd=None, check=True):
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(
        list(a), cwd=cwd, env=env, capture_output=True, text=True,
        check=check,
    )


def git(repo, *a, check=True):
    return sh("git", "-C", str(repo), *a, check=check)


@pytest.fixture
def proj(tmp_path):
    p = tmp_path / "proj"
    p.mkdir()
    git(p, "init", "-b", "main")
    (p / "app.txt").write_text("v1\n")
    git(p, "add", "app.txt")
    git(p, "commit", "-m", "init")
    return p


@pytest.fixture
def plan(tmp_path):
    f = tmp_path / "my-plan.md"
    f.write_text("# my plan\n")
    return f


def setup_plan(proj: Path, plan: Path):
    env = {
        **os.environ, **GIT_ENV,
        "PROJECT_PATH": str(proj), "PROJECT_NAME": "p",
        "PLAN_PATH": str(plan), "PLAN_NAME": plan.name,
        "BRANCH": "my-plan", "AGENT_USER": "", "AGENT_HOME": "",
        "REPO_SOURCE": "",
    }
    r = subprocess.run(
        ["bash", str(SETUP_PLAN)], env=env, capture_output=True, text=True
    )
    assert r.returncode == 0, r.stdout + r.stderr
    return r


def porcelain(proj: Path) -> list[str]:
    return git(proj, "status", "--porcelain", "-uall").stdout.splitlines()


def test_plan_lands_in_dot_plans_with_history_excluded(proj, plan):
    r = setup_plan(proj, plan)
    assert (proj / ".plans" / plan.name).read_text() == "# my plan\n"
    assert (proj / ".plans-history").is_dir()
    assert "plan=.plans/my-plan.md" in r.stdout
    # .plans-history/ is ignored via .git/info/exclude, not .gitignore.
    assert git(proj, "check-ignore", "-q", ".plans-history/x.md",
               check=False).returncode == 0
    assert not (proj / ".gitignore").exists()
    # Only the plan copy shows up — the dirty gate skips .plans/.
    assert porcelain(proj) == [f"?? .plans/{plan.name}"]


def test_legacy_plans_dir_is_migrated(proj, plan):
    legacy = proj / "plans"
    legacy.mkdir()
    (legacy / "old.md").write_text("old\n")
    (legacy / plan.name).write_text("stale copy\n")
    setup_plan(proj, plan)
    assert not legacy.exists()
    assert (proj / ".plans" / "old.md").read_text() == "old\n"
    # The fresh dispatch copy wins over the migrated stale one.
    assert (proj / ".plans" / plan.name).read_text() == "# my plan\n"


def test_legacy_migration_never_overwrites(proj, plan):
    (proj / ".plans").mkdir()
    (proj / ".plans" / "notes.md").write_text("new\n")
    (proj / ".plans" / "same.md").write_text("same\n")
    (proj / "plans").mkdir()
    (proj / "plans" / "notes.md").write_text("legacy\n")
    (proj / "plans" / "same.md").write_text("same\n")
    r = setup_plan(proj, plan)
    assert (proj / ".plans" / "notes.md").read_text() == "new\n"
    assert (proj / "plans" / "notes.md").read_text() == "legacy\n"
    assert not (proj / "plans" / "same.md").exists()
    assert "differ from .plans/" in r.stdout


def test_tracked_plans_dir_is_left_alone(proj, plan):
    (proj / "plans").mkdir()
    (proj / "plans" / "roadmap.md").write_text("project-owned\n")
    git(proj, "add", "plans")
    git(proj, "commit", "-m", "roadmap")
    setup_plan(proj, plan)
    assert (proj / "plans" / "roadmap.md").exists()
    assert not (proj / ".plans" / "roadmap.md").exists()


def test_branch_commit_then_close(proj, plan):
    setup_plan(proj, plan)
    (proj / "app.txt").write_text("v2\n")
    sh("bash", str(UTILS / "git-branch-commit"), "work", cwd=proj)
    files = git(proj, "show", "--name-only", "--format=", "HEAD").stdout.split()
    assert files == ["app.txt"]                       # no drafts mid-branch
    assert (proj / ".plans" / plan.name).exists()

    r = sh("bash", str(UTILS / "git-branch-close"), cwd=proj)
    log = git(proj, "log", "--format=%s", "-3").stdout.splitlines()
    assert log[:2] == ["chore: remove archived plans", "docs: archive plans"]
    archived = git(proj, "show", "--name-only", "--format=", "HEAD~1").stdout
    assert f".plans/{plan.name}" in archived
    assert not (proj / ".plans" / plan.name).exists()
    assert (proj / ".plans-history" / plan.name).read_text() == "# my plan\n"
    # Exclude block already ignores the stash — .gitignore untouched.
    assert "added .plans-history/" not in r.stdout
    assert not (proj / ".gitignore").exists()
    assert porcelain(proj) == []


def test_close_with_seeded_skeleton_gitignore(proj, plan):
    """Checkouts of skeleton-minted repos carry the committed seed
    `.gitignore` — it must not hide `.plans/` from the archive commit."""
    seed = ROOT / "skeleton" / ".gitignore"
    (proj / ".gitignore").write_text(seed.read_text())
    git(proj, "add", ".gitignore")
    git(proj, "commit", "-m", "seed gitignore")
    assert git(proj, "check-ignore", "-q", ".plans/x.md",
               check=False).returncode == 1
    assert git(proj, "check-ignore", "-q", ".plans-history/x.md",
               check=False).returncode == 0

    setup_plan(proj, plan)
    (proj / "app.txt").write_text("v2\n")
    sh("bash", str(UTILS / "git-branch-commit"), "work", cwd=proj)
    files = git(proj, "show", "--name-only", "--format=", "HEAD").stdout.split()
    assert files == ["app.txt"]

    sh("bash", str(UTILS / "git-branch-close"), cwd=proj)
    log = git(proj, "log", "--format=%s", "-3").stdout.splitlines()
    assert log[:2] == ["chore: remove archived plans", "docs: archive plans"]
    archived = git(proj, "show", "--name-only", "--format=", "HEAD~1").stdout
    assert f".plans/{plan.name}" in archived
    assert not (proj / ".plans" / plan.name).exists()
    assert (proj / ".plans-history" / plan.name).read_text() == "# my plan\n"
    assert (proj / ".gitignore").read_text() == seed.read_text()
    assert porcelain(proj) == []
