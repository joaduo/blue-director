"""Shell-level tests for scripts/setup_plan.sh `new` mode base
resolution: the plan branch must start from the NEWEST shared state —
origin/<default> — pushing a strictly-ahead local default branch
first, warning (not silently dropping work) when that can't happen.

Runs the real script with `bash` against real git repos under tmp
dirs. AGENT_USER is left empty so the group-perms block is skipped —
except the perms test, which fakes a distinct agent user + a real
group so the post-checkout re-assert actually runs.
"""
import grp
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
SETUP_PLAN = SCRIPTS_DIR / "setup_plan.sh"


def git(*a, check=True):
    return subprocess.run(
        ["git", *a], capture_output=True, text=True, check=check
    )


def commit(path, msg):
    git(
        "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t",
        "commit", "--allow-empty", "-m", msg,
    )


def repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git("-C", str(path), "init")
    git("-C", str(path), "symbolic-ref", "HEAD", "refs/heads/main")
    commit(path, "init")
    return path


def repo_with_origin(path: Path, remote: Path) -> Path:
    remote.mkdir(parents=True, exist_ok=True)
    git("-C", str(remote), "init", "--bare")
    repo(path)
    git("-C", str(path), "remote", "add", "origin", str(remote))
    git("-C", str(path), "push", "-u", "origin", "main")
    git("-C", str(path), "fetch", "origin")
    return path


def sha(path, ref="HEAD"):
    return git("-C", str(path), "rev-parse", ref).stdout.strip()


def run_setup_plan(
    project: Path, plan: Path, branch="my-plan", *, agent_user="",
    agent_group=None, repo_source="", cwd=None, extra_env=None,
):
    env = os.environ.copy()
    env.update(
        {
            "PROJECT_PATH": str(project),
            "PROJECT_NAME": "p",
            "PLAN_PATH": str(plan),
            "PLAN_NAME": plan.name,
            "BRANCH": branch,
            # Skips the chgrp/chmod block (same user owns everything).
            "AGENT_USER": agent_user,
            "AGENT_HOME": "",
            "REPO_SOURCE": repo_source,
        }
    )
    if extra_env:
        env.update(extra_env)
    if agent_group:
        env["AGENT_GROUP"] = agent_group
    return subprocess.run(
        ["bash", str(SETUP_PLAN)],
        env=env, capture_output=True, text=True,
        cwd=cwd or project,
    )


@pytest.fixture
def plan_file(tmp_path):
    p = tmp_path / "my-plan.md"
    p.write_text("# plan\n")
    return p


def test_new_no_remote_branches_from_local_main(tmp_path, plan_file):
    """No `origin` configured: fall back to local main, no warnings."""
    proj = repo(tmp_path / "proj")
    r = run_setup_plan(proj, plan_file)
    assert r.returncode == 0, r.stderr
    assert "WARN" not in r.stdout + r.stderr
    assert sha(proj) == sha(proj, "main")
    assert git("-C", str(proj), "branch", "--show-current").stdout.strip() == "my-plan"
    assert (proj / ".plans" / plan_file.name).exists()
    assert not (proj / "plans").exists()


def test_new_remote_ahead_branches_from_origin(tmp_path, plan_file):
    """origin/main ahead of local main -> base is the remote tip."""
    proj, remote = tmp_path / "proj", tmp_path / "remote.git"
    repo_with_origin(proj, remote)
    # Publish a newer commit through a throwaway branch so local
    # `main` stays behind.
    git("-C", str(proj), "checkout", "-b", "wip")
    commit(proj, "upstream work")
    remote_sha = sha(proj)
    git("-C", str(proj), "push", "origin", "wip:main")
    git("-C", str(proj), "checkout", "main")
    git("-C", str(proj), "branch", "-D", "wip")
    assert sha(proj, "main") != remote_sha

    r = run_setup_plan(proj, plan_file)
    assert r.returncode == 0, r.stderr
    assert sha(proj) == remote_sha
    assert "behind origin/main" in r.stdout + r.stderr


def test_new_local_ahead_pushes_then_uses_origin(tmp_path, plan_file):
    """Local main ahead -> pushed to origin, branch rides remote ref."""
    proj, remote = tmp_path / "proj", tmp_path / "remote.git"
    repo_with_origin(proj, remote)
    commit(proj, "unpushed local work")
    local_sha = sha(proj, "main")
    assert sha(remote, "main") != local_sha

    r = run_setup_plan(proj, plan_file)
    assert r.returncode == 0, r.stderr
    # The push landed: remote + tracking ref caught up.
    assert sha(remote, "main") == local_sha
    assert sha(proj, "origin/main") == local_sha
    assert sha(proj) == local_sha
    assert "pushed local 'main'" in r.stdout + r.stderr


def test_new_diverged_aborts(tmp_path, plan_file):
    """Divergence can't fast-forward push -> hard error, no branch
    created, HEAD untouched. Silently picking a side would hide the
    conflict."""
    proj, remote = tmp_path / "proj", tmp_path / "remote.git"
    repo_with_origin(proj, remote)
    git("-C", str(proj), "checkout", "-b", "wip")
    commit(proj, "upstream work")
    git("-C", str(proj), "push", "origin", "wip:main")
    git("-C", str(proj), "checkout", "main")
    git("-C", str(proj), "branch", "-D", "wip")
    commit(proj, "local-only work")  # now 1 ahead, 1 behind

    r = run_setup_plan(proj, plan_file)
    assert r.returncode != 0
    assert "diverged" in r.stderr
    assert git("-C", str(proj), "branch", "--show-current").stdout.strip() == "main"


def test_new_push_failure_aborts(tmp_path, plan_file):
    """Local ahead but the remote is unreachable/rejects -> hard
    error rather than silently branching from the local ref."""
    proj, remote = tmp_path / "proj", tmp_path / "remote.git"
    repo_with_origin(proj, remote)
    commit(proj, "unpushed local work")
    # origin still configured, but nothing listens there anymore.
    git("-C", str(proj), "remote", "set-url", "origin",
        str(tmp_path / "gone.git"))

    r = run_setup_plan(proj, plan_file)
    assert r.returncode != 0
    assert "push failed" in r.stderr


def test_new_reuses_existing_branch(tmp_path, plan_file):
    """Re-dispatch: an existing plan branch is checked out, never
    rebased or overwritten."""
    proj = repo(tmp_path / "proj")
    git("-C", str(proj), "checkout", "-b", "my-plan")
    commit(proj, "prior agent work")
    prior = sha(proj)
    git("-C", str(proj), "checkout", "main")

    r = run_setup_plan(proj, plan_file)
    assert r.returncode == 0, r.stderr
    assert sha(proj) == prior


def test_new_local_source_branches_from_source_tip(tmp_path, plan_file):
    """Local-path REPO_SOURCE: the base is the SOURCE's checked-out
    branch tip — mirrored into refs/blue-agent/source/*, origin never
    consulted (proj has none, and its own `main` is unrelated)."""
    src = repo(tmp_path / "src")
    proj = repo(tmp_path / "proj")
    commit(src, "source-only work")
    src_sha = sha(src)
    assert sha(proj, "main") != src_sha

    r = run_setup_plan(proj, plan_file, repo_source=str(src))
    assert r.returncode == 0, r.stderr
    assert sha(proj) == src_sha
    assert sha(proj, "refs/blue-agent/source/main") == src_sha
    assert git("-C", str(proj), "branch", "--show-current").stdout.strip() == "my-plan"


def test_new_local_source_detached_head_bases_on_tip(tmp_path, plan_file):
    """A source on a detached HEAD still offers a base: its tip is
    fetched via HEAD and the plan branch starts there."""
    src = repo(tmp_path / "src")
    proj = repo(tmp_path / "proj")
    commit(src, "extra")
    detached = sha(src)
    git("-C", str(src), "checkout", "--detach", detached)
    git("-C", str(src), "checkout", "-b", "ahead")
    commit(src, "not the source tip")   # main stays at `detached`
    git("-C", str(src), "checkout", "--detach", detached)

    r = run_setup_plan(proj, plan_file, repo_source=str(src))
    assert r.returncode == 0, r.stderr
    assert sha(proj) == detached


def test_new_local_source_missing_aborts(tmp_path, plan_file):
    """Configured local source gone from disk -> hard error, never a
    silent fallthrough to origin/local refs."""
    proj = repo(tmp_path / "proj")
    r = run_setup_plan(
        proj, plan_file, repo_source=str(tmp_path / "gone")
    )
    assert r.returncode != 0
    assert "does not exist" in r.stderr
    assert git("-C", str(proj), "branch", "--show-current").stdout.strip() == "main"


def test_new_local_source_not_a_repo_aborts(tmp_path, plan_file):
    proj = repo(tmp_path / "proj")
    (tmp_path / "plain").mkdir()
    r = run_setup_plan(
        proj, plan_file, repo_source=str(tmp_path / "plain")
    )
    assert r.returncode != 0
    assert "not a git repo" in r.stderr


def test_new_local_source_unborn_aborts(tmp_path, plan_file):
    """A git repo with zero commits has no base to offer."""
    proj = repo(tmp_path / "proj")
    src = tmp_path / "src"
    src.mkdir()
    git("-C", str(src), "init", "-b", "main")
    r = run_setup_plan(proj, plan_file, repo_source=str(src))
    assert r.returncode != 0
    assert "no commits" in r.stderr


def test_new_local_source_fetch_disabled_uses_mirror(tmp_path, plan_file):
    """BRANCH_FETCH=0 + local source: no fetch happens; the cached
    mirror ref is the base (a plain local branch otherwise)."""
    src = repo(tmp_path / "src")
    proj = repo(tmp_path / "proj")
    commit(src, "source-only work")
    git("-C", str(proj), "fetch", "--quiet", str(src),
        "+refs/heads/*:refs/blue-agent/source/*")
    src_sha = sha(src)
    commit(src, "never fetched")

    r = run_setup_plan(
        proj, plan_file, repo_source=str(src),
        extra_env={"BRANCH_FETCH": "0"},
    )
    assert r.returncode == 0, r.stderr
    assert sha(proj) == src_sha   # mirror tip, not the newer commit


def test_new_remote_source_uses_origin(tmp_path, plan_file):
    """URL-shaped REPO_SOURCE keeps the origin-based resolution —
    unchanged behavior."""
    proj, remote = tmp_path / "proj", tmp_path / "remote.git"
    repo_with_origin(proj, remote)
    git("-C", str(proj), "checkout", "-b", "wip")
    commit(proj, "upstream work")
    remote_sha = sha(proj)
    git("-C", str(proj), "push", "origin", "wip:main")
    git("-C", str(proj), "checkout", "main")
    git("-C", str(proj), "branch", "-D", "wip")

    r = run_setup_plan(
        proj, plan_file,
        repo_source="https://github.com/acme/proj.git",
    )
    assert r.returncode == 0, r.stderr
    assert sha(proj) == remote_sha


def test_unborn_checkout_refuses_clearly(tmp_path, plan_file):
    """Clone of an EMPTY remote (`bsec project add --empty` — no seed
    commit): unborn HEAD has no base to branch from in ANY mode, so
    dispatch refuses plainly instead of dying on git's 'not a
    commit'. The way back is a repo_url late import or a manual push."""
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git("-C", str(remote), "init", "--bare", "-b", "main")
    proj = tmp_path / "proj"
    git("clone", str(remote), str(proj))
    assert git(
        "-C", str(proj), "rev-parse", "--verify", "HEAD",
        check=False,
    ).returncode != 0  # unborn

    for mode in ("new", "from", "current"):
        r = run_setup_plan(
            proj, plan_file,
            extra_env={"BRANCH_MODE": mode, "BRANCH_BASE": "main"},
        )
        assert r.returncode != 0, mode
        assert "canonical repo is empty" in r.stderr, mode
        assert "unborn HEAD" in r.stderr, mode


def test_group_perms_reasserted_after_checkout(tmp_path, plan_file):
    """The core regression: an orchestrator-side `git checkout`
    recreates worktree + .git files with umask 022 (644/755 — the
    agent hits Permission denied). setup_plan must re-assert the
    group-shared model on BOTH after the branch switch."""
    proj = repo(tmp_path / "proj")
    (proj / "file.txt").write_text("work\n")
    (proj / "subdir").mkdir()
    (proj / "subdir" / "nested.txt").write_text("nested\n")
    git("-C", str(proj), "add", ".")
    commit(proj, "files")
    # Degrade to what a caller-umask checkout leaves behind.
    os.chmod(proj / "file.txt", 0o644)
    os.chmod(proj / "subdir", 0o755)
    os.chmod(proj / "subdir" / "nested.txt", 0o600)

    # Distinct AGENT_USER arms the fixup; the group is the caller's
    # own primary group so chgrp is legal without sudo.
    r = run_setup_plan(
        proj,
        plan_file,
        agent_user="someone-else",
        agent_group=grp.getgrgid(os.getgid()).gr_name,
    )
    assert r.returncode == 0, r.stderr

    bad = []
    for dirpath, dirnames, filenames in os.walk(proj):
        for name in (*dirnames, *filenames):
            p = os.path.join(dirpath, name)
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                continue
            if not st.st_mode & stat.S_IWGRP:
                bad.append(p)
    assert bad == [], f"still not group-writable: {bad}"
    # setgid survived on dirs — new agent files stay group-shared.
    assert os.stat(proj / "subdir").st_mode & stat.S_ISGID
    assert os.stat(proj / ".git").st_mode & stat.S_ISGID


def _own_group():
    """The caller's primary group — chgrp is legal without sudo."""
    return grp.getgrgid(os.getgid()).gr_name


def _seed_namespaced_ref(proj, local, namespaced):
    """Push a local branch to origin under <user>/<name> — the
    publish form — and drop the local ref so only the namespaced
    remote-tracking ref knows the commits."""
    git("-C", str(proj), "checkout", "-b", local)
    commit(proj, f"{local} work")
    tip = sha(proj)
    git(
        "-C", str(proj), "push", "origin",
        f"{local}:refs/heads/{namespaced}",
    )
    git("-C", str(proj), "checkout", "main")
    git("-C", str(proj), "branch", "-D", local)
    git("-C", str(proj), "fetch", "--quiet", "origin")
    return tip


def test_from_mode_namespaced_store_base(tmp_path, plan_file):
    """mode=from falls through to origin/<AGENT_USER>/<base> — the
    namespaced store ref finished-branch publishes write to."""
    proj, remote = tmp_path / "proj", tmp_path / "remote.git"
    repo_with_origin(proj, remote)
    tip = _seed_namespaced_ref(proj, "feat", "work/feat")

    r = run_setup_plan(
        proj, plan_file,
        agent_user="work", agent_group=_own_group(),
        extra_env={"BRANCH_MODE": "from", "BRANCH_BASE": "feat"},
    )
    assert r.returncode == 0, r.stderr
    cur = git(
        "-C", str(proj), "branch", "--show-current"
    ).stdout.strip()
    assert cur == "my-plan"
    assert sha(proj) == tip
    # `create` keeps --no-track — no upstream pairs with the
    # namespaced ref.
    up = git(
        "-C", str(proj), "rev-parse", "--abbrev-ref",
        "my-plan@{upstream}", check=False,
    )
    assert up.returncode != 0


def test_from_mode_namespaced_base_needs_agent_user(
    tmp_path, plan_file
):
    """Without AGENT_USER the namespaced probe never runs — the same
    base reports as an unknown ref, no silent fallback."""
    proj, remote = tmp_path / "proj", tmp_path / "remote.git"
    repo_with_origin(proj, remote)
    _seed_namespaced_ref(proj, "feat", "work/feat")

    r = run_setup_plan(
        proj, plan_file,
        extra_env={"BRANCH_MODE": "from", "BRANCH_BASE": "feat"},
    )
    assert r.returncode != 0
    assert "unknown base ref 'feat'" in r.stderr


def test_branch_name_tracks_namespaced_store_ref(tmp_path, plan_file):
    """Continue-existing: a BRANCH_NAME living only as
    origin/<AGENT_USER>/<name> gets `checkout -b` + tracking — the
    new local branch sees the namespaced store ref as upstream."""
    proj, remote = tmp_path / "proj", tmp_path / "remote.git"
    repo_with_origin(proj, remote)
    tip = _seed_namespaced_ref(
        proj, "finished-plan", "work/finished-plan"
    )

    r = run_setup_plan(
        proj, plan_file,
        agent_user="work", agent_group=_own_group(),
        extra_env={"BRANCH_NAME": "finished-plan"},
    )
    assert r.returncode == 0, r.stderr
    cur = git(
        "-C", str(proj), "branch", "--show-current"
    ).stdout.strip()
    assert cur == "finished-plan"
    assert sha(proj) == tip
    up = git(
        "-C", str(proj), "rev-parse", "--abbrev-ref",
        "finished-plan@{upstream}",
    ).stdout.strip()
    assert up == "origin/work/finished-plan"
