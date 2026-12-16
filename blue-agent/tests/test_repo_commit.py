"""repo_commit tests — POST /repo/commit's broker op.

Runs `git branch-commit` on a checkout: pending work lands on the
current branch (`.plans/` excluded by the script's own convention),
a clean checkout is a no-op, busy/unknown targets refuse.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blue_agent.broker import BlueError, RepoError  # noqa: E402

from test_agent_users import make_agent_broker  # noqa: F401,E402  (reuse)
from test_repo_sync import (  # noqa: E402
    git,
    homes,  # fixture
    make_broker,
    project_dir,
    repos,  # fixture
    run,
    sha,
)


def test_commit_pending_work(tmp_path, homes, repos):
    agent = repos["agent"]
    git(agent, "config", "user.email", "t@t")
    git(agent, "config", "user.name", "t")
    broker = make_broker(tmp_path, homes, repos["src"])
    (agent / "work.txt").write_text("new work\n")
    before = sha(agent)
    out = run(broker.repo_commit("alpha"))
    assert out["committed"] is True
    assert out["project"] == "alpha"
    assert out["branch"] == "main"
    assert out["before_sha"] == before
    assert out["head"] == sha(agent) != before
    assert out["dirty"] is False
    names = git(agent, "show", "--name-only", "--pretty=", "HEAD").stdout
    assert "work.txt" in names
    run(broker.shutdown())


def test_commit_plans_stay_out(tmp_path, homes, repos):
    agent = repos["agent"]
    git(agent, "config", "user.email", "t@t")
    git(agent, "config", "user.name", "t")
    broker = make_broker(tmp_path, homes, repos["src"])
    plans = agent / ".plans"
    plans.mkdir()
    (plans / "p.md").write_text("plan\n")
    (agent / "work.txt").write_text("w\n")
    out = run(broker.repo_commit("alpha"))
    assert out["committed"] is True
    tree = git(agent, "ls-tree", "-r", "--name-only", "HEAD").stdout
    assert ".plans/p.md" not in tree
    assert "work.txt" in tree
    # `.plans/` still sits uncommitted in the checkout — the agent's
    # copy, archived later by branch-close.
    assert (plans / "p.md").exists()
    run(broker.shutdown())


def test_clean_checkout_is_noop(tmp_path, homes, repos):
    agent = repos["agent"]
    # The script ignores .plans-history on first use — pre-seed the
    # rule so the checkout is truly clean.
    git(agent, "config", "user.email", "t@t")
    git(agent, "config", "user.name", "t")
    (agent / ".gitignore").write_text(".plans-history\n")
    git(agent, "add", ".gitignore")
    git(agent, "commit", "-m", "ignore plans history")
    broker = make_broker(tmp_path, homes, repos["src"])
    out = run(broker.repo_commit("alpha"))
    assert out["committed"] is False
    assert out["head"] == out["before_sha"] == sha(agent)
    run(broker.shutdown())


def test_busy_checkout_refused(tmp_path, homes, repos):
    agent = repos["agent"]
    broker = make_broker(tmp_path, homes, repos["src"])
    blue_id = run(
        broker.create_session(cwd=str(agent), agent="devin", prompt="hi")
    )
    # FakeSession idles between turns — mark a live turn so the
    # checkout is provably busy.
    broker._entries[blue_id].session.status = "running"
    with pytest.raises(RepoError) as ei:
        run(broker.repo_commit("alpha"))
    assert ei.value.details["code"] == "checkout_busy"
    assert ei.value.status == 409
    run(broker.shutdown())


def test_unknown_and_unprovisioned(tmp_path, homes, repos):
    broker = make_broker(tmp_path, homes, repos["src"])
    with pytest.raises(RepoError) as ei:
        run(broker.repo_commit("nope"))
    assert ei.value.details["code"] == "unknown_project"
    # A sibling name that is not a verified worktree refuses.
    with pytest.raises(BlueError, match="verified worktree"):
        run(broker.repo_commit("alpha", checkout="alpha-7"))
    run(broker.shutdown())
