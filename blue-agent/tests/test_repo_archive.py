"""repo_archive_dirty tests — POST /repo/archive-dirty's broker op.

Shelve-style snapshot of a checkout's dirty state onto a stacking
``archive-dirty/<branch>/<n>`` branch: contract dirs excluded, the
worktree returns to its original ref clean, clean trees refuse
``not_dirty``, busy checkouts refuse ``checkout_busy``, detached
HEAD names the branch ``detached-<sha7>``.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blue_agent.broker import BlueError, RepoError  # noqa: E402

from test_agent_users import make_agent_broker  # noqa: F401,E402  (reuse)
from test_repo_sync import (  # noqa: E402
    branch,
    git,
    homes,  # fixture
    make_broker,
    repos,  # fixture
    run,
    sha,
)


def ident(agent):
    git(agent, "config", "user.email", "t@t")
    git(agent, "config", "user.name", "t")


def test_archive_lands_on_numbered_branch(tmp_path, homes, repos):
    agent = repos["agent"]
    ident(agent)
    broker = make_broker(tmp_path, homes, repos["src"])
    before = sha(agent)
    (agent / "work.txt").write_text("uncommitted\n")
    out = run(broker.repo_archive_dirty("alpha"))
    assert out["archive_branch"] == "archive-dirty/main/1"
    assert out["project"] == "alpha"
    assert out["files"] == 1
    assert out["dirty"] is False
    # The original branch tip does not move; worktree is clean.
    assert out["head"] == before
    assert sha(agent) == before
    assert branch(agent) == "main"
    assert git(agent, "status", "--porcelain").stdout.strip() == ""
    names = git(
        agent, "ls-tree", "-r", "--name-only", "archive-dirty/main/1"
    ).stdout
    assert "work.txt" in names
    run(broker.shutdown())


def test_second_archive_stacks(tmp_path, homes, repos):
    agent = repos["agent"]
    ident(agent)
    broker = make_broker(tmp_path, homes, repos["src"])
    (agent / "work.txt").write_text("first\n")
    out = run(broker.repo_archive_dirty("alpha"))
    assert out["archive_branch"] == "archive-dirty/main/1"
    (agent / "work2.txt").write_text("second\n")
    out = run(broker.repo_archive_dirty("alpha"))
    assert out["archive_branch"] == "archive-dirty/main/2"
    names = git(
        agent, "ls-tree", "-r", "--name-only", "archive-dirty/main/2"
    ).stdout
    assert "work2.txt" in names
    run(broker.shutdown())


def test_contract_dirs_stay_out(tmp_path, homes, repos):
    agent = repos["agent"]
    ident(agent)
    broker = make_broker(tmp_path, homes, repos["src"])
    plans = agent / ".plans"
    plans.mkdir()
    (plans / "p.md").write_text("plan\n")
    hist = agent / ".plans-history"
    hist.mkdir()
    (hist / "h.md").write_text("archived plan\n")
    (agent / "work.txt").write_text("w\n")
    out = run(broker.repo_archive_dirty("alpha"))
    assert out["files"] == 1  # contract dirs never count as dirty
    assert out["dirty"] is False
    names = git(
        agent, "ls-tree", "-r", "--name-only", out["archive_branch"]
    ).stdout
    assert "work.txt" in names
    assert ".plans/p.md" not in names
    assert ".plans-history/h.md" not in names
    # The dirs stay behind uncommitted — probe-invisible but real.
    assert (plans / "p.md").exists()
    assert (hist / "h.md").exists()
    run(broker.shutdown())


def test_clean_checkout_refused(tmp_path, homes, repos):
    broker = make_broker(tmp_path, homes, repos["src"])
    with pytest.raises(RepoError) as ei:
        run(broker.repo_archive_dirty("alpha"))
    assert ei.value.details["code"] == "not_dirty"
    assert ei.value.status == 409
    run(broker.shutdown())


def test_busy_checkout_refused(tmp_path, homes, repos):
    agent = repos["agent"]
    broker = make_broker(tmp_path, homes, repos["src"])
    blue_id = run(
        broker.create_session(
            cwd=str(agent), agent="devin", prompt="hi"
        )
    )
    # FakeSession idles between turns — mark a live turn so the
    # checkout is provably busy.
    broker._entries[blue_id].session.status = "running"
    (agent / "work.txt").write_text("uncommitted\n")
    with pytest.raises(RepoError) as ei:
        run(broker.repo_archive_dirty("alpha"))
    assert ei.value.details["code"] == "checkout_busy"
    assert ei.value.status == 409
    run(broker.shutdown())


def test_detached_head_names_detached_sha(tmp_path, homes, repos):
    agent = repos["agent"]
    ident(agent)
    head = sha(agent)
    git(agent, "checkout", "--detach", "HEAD")
    broker = make_broker(tmp_path, homes, repos["src"])
    (agent / "work.txt").write_text("uncommitted\n")
    out = run(broker.repo_archive_dirty("alpha"))
    assert (
        out["archive_branch"]
        == f"archive-dirty/detached-{head[:7]}/1"
    )
    assert out["dirty"] is False
    # Still detached at the same commit after the snapshot.
    assert sha(agent) == head
    run(broker.shutdown())


def test_unknown_and_unverified_checkout(tmp_path, homes, repos):
    agent = repos["agent"]
    ident(agent)
    broker = make_broker(tmp_path, homes, repos["src"])
    (agent / "work.txt").write_text("uncommitted\n")
    with pytest.raises(RepoError) as ei:
        run(broker.repo_archive_dirty("nope"))
    assert ei.value.details["code"] == "unknown_project"
    # A sibling name that is not a verified worktree refuses.
    with pytest.raises(BlueError, match="verified worktree"):
        run(broker.repo_archive_dirty("alpha", checkout="alpha-7"))
    run(broker.shutdown())
