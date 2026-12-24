"""Repo administration tests — real local source/agent checkouts.

Covers repo_status's comparison pair, source_to_agent fetch+ff,
agent_to_source pushes (namespaced default, checked-out-branch
opt-in), dirty preserve, non-fast-forward refusal, worktree
selection, busy-checkout refusal, repo_branch ops and on-demand
provisioning."""
import asyncio
import grp
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blue_agent.broker import BlueError, DirtyCheckoutError, RepoError

from test_agent_users import make_agent_broker  # noqa: F401  (reuse)


_LOOP = asyncio.new_event_loop()


def run(coro):
    return _LOOP.run_until_complete(coro)


def git(repo, *args, check=True, cwd=None):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=check,
        capture_output=True,
        text=True,
    )


def commit(repo, name, text):
    (Path(repo) / name).write_text(text)
    git(repo, "add", name)
    git(
        repo, "-c", "user.email=t@t", "-c", "user.name=t",
        "commit", "-m", f"add {name}",
    )
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def seed_repo(path: Path) -> Path:
    """A real git checkout with one committed file on `main`."""
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", "main")
    commit(path, "file.txt", "hello\n")
    return path


def clone(src, dst: Path) -> Path:
    subprocess.run(
        ["git", "clone", "--quiet", str(src), str(dst)],
        check=True,
        capture_output=True,
        text=True,
    )
    return dst


def sha(repo, ref="HEAD"):
    return git(repo, "rev-parse", ref).stdout.strip()


def branch(repo):
    return git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


def users_cfg(src):
    """agent_users mapping: user `work` owns project `alpha` whose
    canonical source is the tmp repo at ``src``."""
    return {
        "work": {
            "path": "~/projects",
            "projects": {"alpha": {"repo": str(src)}},
        },
    }


def project_dir(homes, user="work", name="alpha"):
    return Path(homes[user]) / "projects" / name


@pytest.fixture
def homes(monkeypatch, tmp_path):
    h = {"work": str(tmp_path / "work"), "myuser": str(tmp_path / "myuser")}
    monkeypatch.setattr("blue_agent.broker.agent_home", lambda u: h.get(u))
    monkeypatch.setattr(
        "blue_agent.agent_users.agent_home", lambda u: h.get(u)
    )
    return h


@pytest.fixture
def repos(tmp_path, homes):
    """source repo + agent clone (origin made unreachable so syncs can
    only flow through the configured local source path)."""
    src = seed_repo(tmp_path / "src")
    agent = clone(src, project_dir(homes))
    git(agent, "remote", "set-url", "origin", "/nonexistent/origin")
    return {"src": src, "agent": agent}


def make_broker(tmp_path, homes, src, **kw):
    return make_agent_broker(tmp_path, homes, users=users_cfg(src), **kw)


# -- repo_status -------------------------------------------------------


def test_repo_status_reports_source_and_pair(tmp_path, homes, repos):
    broker = make_broker(tmp_path, homes, repos["src"])
    st = run(broker.repo_status("alpha"))
    assert st["project"] == "alpha"
    assert st["agent_user"] == "work"
    src = st["source"]
    assert src["repo"] == str(repos["src"])
    assert src["local"] is True
    assert src["branch"] == "main"
    assert src["last_commit"]["subject"].startswith("add file.txt")
    c = st["checkouts"][0]
    assert c["provisioned"] is True
    assert c["branch"] == "main"
    assert c["dirty"] is False
    assert c["busy"] is False
    comp = c["comparison"]
    assert comp["source_ref"] == "main"
    assert comp["target_ref"] == "main"
    assert comp["fetched"] is True
    assert comp["ahead"] == 0 and comp["behind"] == 0
    # Flat mirrors exist for the main checkout.
    assert st["comparison"]["source_ref"] == "main"
    run(broker.shutdown())


def test_repo_status_behind_after_source_commit(
    tmp_path, homes, repos
):
    broker = make_broker(tmp_path, homes, repos["src"])
    commit(repos["src"], "new.txt", "main-user work\n")
    st = run(broker.repo_status("alpha"))
    comp = st["comparison"]
    assert comp["behind"] == 1
    assert comp["ahead"] == 0
    run(broker.shutdown())


def test_repo_status_unknown_and_ambiguous(tmp_path, homes, repos):
    broker = make_broker(tmp_path, homes, repos["src"])
    with pytest.raises(RepoError) as ei:
        run(broker.repo_status("nope"))
    assert ei.value.details["code"] == "unknown_project"
    # Two users with the same project name -> ambiguity error.
    users = {
        "work": {"path": "~/projects",
                 "projects": {"alpha": {"repo": str(repos["src"])}}},
        "myuser": {"path": "~/projects",
                 "projects": {"alpha": {"repo": str(repos["src"])}}},
    }
    broker2 = make_agent_broker(tmp_path, homes, users=users)
    with pytest.raises(RepoError) as ei:
        run(broker2.repo_status("alpha"))
    assert ei.value.details["code"] == "ambiguous_project"
    # Qualified ref resolves.
    st = run(broker2.repo_status("work/alpha"))
    assert st["project"] == "alpha"
    run(broker.shutdown())
    run(broker2.shutdown())


def test_repo_status_never_accepts_paths(tmp_path, homes, repos):
    broker = make_broker(tmp_path, homes, repos["src"])
    with pytest.raises(RepoError) as ei:
        run(broker.repo_status(str(repos["src"])))
    assert ei.value.details["code"] == "unknown_project"
    run(broker.shutdown())


# -- repo_sync: source -> agent ----------------------------------------


def test_source_to_agent_ffs_checkout(tmp_path, homes, repos):
    src, agent = repos["src"], repos["agent"]
    new = commit(src, "two.txt", "main user commit\n")
    broker = make_broker(tmp_path, homes, src)
    out = run(broker.repo_sync("alpha", "source_to_agent"))
    assert out["direction"] == "source_to_agent"
    assert out["source"]["ref"] == "main"
    assert out["target"]["ref"] == "main"
    assert out["before"]["behind"] == 1
    assert out["after"]["behind"] == 0
    assert out["on_target"] is True
    assert out["switched"] is False
    assert sha(agent, "main") == new
    assert branch(agent) == "main"
    run(broker.shutdown())


def test_source_to_agent_explicit_refs_no_switch(
    tmp_path, homes, repos
):
    src, agent = repos["src"], repos["agent"]
    git(src, "checkout", "-b", "feature")
    feat = commit(src, "feat.txt", "feature work\n")
    git(src, "checkout", "main")
    broker = make_broker(tmp_path, homes, src)
    out = run(
        broker.repo_sync(
            "alpha",
            "source_to_agent",
            source_ref="feature",
            target_ref="work-feature",
        )
    )
    assert out["source"]["ref"] == "feature"
    assert out["target"]["ref"] == "work-feature"
    assert sha(agent, "work-feature") == feat
    # Receiving checkout NOT switched (branch switching is opt-in).
    assert branch(agent) == "main"
    assert out["on_target"] is False
    run(broker.shutdown())


def test_source_to_agent_switch_to_target(tmp_path, homes, repos):
    src, agent = repos["src"], repos["agent"]
    git(src, "checkout", "-b", "feature")
    commit(src, "feat.txt", "feature work\n")
    git(src, "checkout", "main")
    broker = make_broker(tmp_path, homes, src)
    out = run(
        broker.repo_sync(
            "alpha",
            "source_to_agent",
            source_ref="feature",
            target_ref="work-feature",
            switch_to_target=True,
        )
    )
    assert out["switched"] is True
    assert branch(agent) == "work-feature"
    run(broker.shutdown())


def test_source_to_agent_dirty_fail_then_preserve(
    tmp_path, homes, repos
):
    src, agent = repos["src"], repos["agent"]
    commit(src, "two.txt", "main user commit\n")
    (agent / "file.txt").write_text("agent edits\n")
    broker = make_broker(tmp_path, homes, src)
    with pytest.raises(DirtyCheckoutError) as ei:
        run(broker.repo_sync("alpha", "source_to_agent"))
    assert ei.value.details["code"] == "dirty_checkout"
    out = run(
        broker.repo_sync("alpha", "source_to_agent", dirty="preserve")
    )
    assert out["pre_setup_branch"] == "main--pre-setup"
    assert branch(agent) == "main"
    # Snapshot holds the agent's edit; worktree is clean after.
    snap = sha(agent, "main--pre-setup")
    assert snap
    st = git(agent, "status", "--porcelain").stdout
    assert st.strip() == ""
    run(broker.shutdown())


def test_source_to_agent_non_ff_refused(tmp_path, homes, repos):
    src, agent = repos["src"], repos["agent"]
    commit(src, "two.txt", "main user commit\n")
    commit(agent, "agent.txt", "divergent agent commit\n")
    broker = make_broker(tmp_path, homes, src)
    with pytest.raises(RepoError) as ei:
        run(broker.repo_sync("alpha", "source_to_agent"))
    assert ei.value.details["code"] == "non_fast_forward"
    # The divergent commit is still the agent's tip.
    assert "agent.txt" in git(agent, "ls-files").stdout
    run(broker.shutdown())


def test_repo_sync_not_provisioned(tmp_path, homes, repos):
    # Remove the checkout entirely.
    import shutil

    shutil.rmtree(repos["agent"])
    broker = make_broker(tmp_path, homes, repos["src"])
    with pytest.raises(RepoError) as ei:
        run(broker.repo_sync("alpha", "source_to_agent"))
    assert ei.value.details["code"] == "not_provisioned"
    run(broker.shutdown())


def test_repo_sync_validation(tmp_path, homes, repos):
    broker = make_broker(tmp_path, homes, repos["src"])
    with pytest.raises(BlueError, match="invalid direction"):
        run(broker.repo_sync("alpha", "sideways"))
    with pytest.raises(BlueError, match="invalid dirty mode"):
        run(
            broker.repo_sync(
                "alpha", "source_to_agent", dirty="wipe"
            )
        )
    with pytest.raises(BlueError, match="invalid sync mode"):
        run(
            broker.repo_sync(
                "alpha", "source_to_agent", mode="rebase"
            )
        )
    run(broker.shutdown())


# -- repo_sync: agent -> source ----------------------------------------


def test_agent_to_source_namespaced_default(tmp_path, homes, repos):
    src, agent = repos["src"], repos["agent"]
    new = commit(agent, "agent.txt", "agent work\n")
    broker = make_broker(tmp_path, homes, src)
    out = run(broker.repo_sync("alpha", "agent_to_source"))
    assert out["direction"] == "agent_to_source"
    assert out["source"]["ref"] == "main"
    # Default target is namespaced — the source's own `main` is never
    # written without an explicit target_ref.
    assert out["target"]["ref"] == "work/main"
    assert out["pushed_ref"] == "refs/heads/work/main"
    assert sha(src, "refs/heads/work/main") == new
    assert sha(src, "main") != new
    run(broker.shutdown())


def test_agent_to_source_explicit_ref(tmp_path, homes, repos):
    src, agent = repos["src"], repos["agent"]
    git(agent, "checkout", "-b", "agent-feature")
    new = commit(agent, "feat.txt", "agent feature\n")
    broker = make_broker(tmp_path, homes, src)
    out = run(
        broker.repo_sync(
            "alpha",
            "agent_to_source",
            source_ref="agent-feature",
            target_ref="review/feat",
        )
    )
    assert out["source"]["ref"] == "agent-feature"
    assert out["target"]["ref"] == "review/feat"
    assert sha(src, "refs/heads/review/feat") == new
    run(broker.shutdown())


def test_agent_to_source_checked_out_target_needs_switch(
    tmp_path, homes, repos
):
    src, agent = repos["src"], repos["agent"]
    new = commit(agent, "agent.txt", "agent work\n")
    broker = make_broker(tmp_path, homes, src)
    # `main` is checked out in the source worktree — refuse by default.
    with pytest.raises(RepoError) as ei:
        run(
            broker.repo_sync(
                "alpha", "agent_to_source", target_ref="main"
            )
        )
    assert ei.value.details["code"] == "branch_checked_out"
    assert ei.value.status == 409
    # Opt in: the source worktree fast-forwards to the agent tip.
    out = run(
        broker.repo_sync(
            "alpha",
            "agent_to_source",
            target_ref="main",
            switch_to_target=True,
        )
    )
    assert out["switched"] is True
    assert sha(src, "main") == new
    run(broker.shutdown())


def test_agent_to_source_non_ff_refused(tmp_path, homes, repos):
    """A push that would rewrite the source's history is refused with
    the structured non_fast_forward before any transport runs."""
    src, agent = repos["src"], repos["agent"]
    # The source's `review` branch gets a commit the agent lacks.
    git(src, "checkout", "-b", "review")
    commit(src, "src-only.txt", "source only\n")
    git(src, "checkout", "main")
    commit(agent, "agent.txt", "agent work\n")
    broker = make_broker(tmp_path, homes, src)
    with pytest.raises(RepoError) as ei:
        run(
            broker.repo_sync(
                "alpha", "agent_to_source", target_ref="review"
            )
        )
    assert ei.value.details["code"] == "non_fast_forward"
    assert "rewrite history" in ei.value.details["message"]
    # The source tip is untouched.
    assert "src-only.txt" in git(
        src, "ls-tree", "--name-only", "review"
    ).stdout
    run(broker.shutdown())


def test_local_source_receive_hardened(tmp_path, homes, repos):
    """Repo-admin ops lazily assert the receive.deny* matrix on the
    configured local source — the migration for pre-existing repos:
    agent pushes may only fast-forward and never delete branches."""
    src, agent = repos["src"], repos["agent"]
    broker = make_broker(tmp_path, homes, src)
    run(broker.repo_status("alpha"))
    for key, want in (
        ("receive.denyNonFastForwards", "true"),
        ("receive.denyDeletes", "true"),
        ("receive.denyCurrentBranch", "refuse"),
    ):
        assert git(src, "config", "--get", key).stdout.strip() == want
    # A raw force push that would drop a source commit, and a branch
    # delete, are refused at receive — `review` is not the checked-out
    # branch so only the deny matrix stands in the way.
    git(src, "checkout", "-b", "review")
    commit(src, "src-only.txt", "source only\n")
    git(src, "checkout", "main")
    commit(agent, "agent.txt", "agent work\n")
    r = git(
        agent, "push", "--force", str(src), "main:refs/heads/review",
        check=False,
    )
    assert r.returncode != 0
    r = git(agent, "push", str(src), ":refs/heads/review", check=False)
    assert r.returncode != 0
    assert sha(src, "review") != sha(agent, "main")
    run(broker.shutdown())


def test_agent_to_source_source_dirty_preserve(tmp_path, homes, repos):
    src, agent = repos["src"], repos["agent"]
    commit(agent, "agent.txt", "agent work\n")
    (src / "file.txt").write_text("main user WIP\n")
    broker = make_broker(tmp_path, homes, src)
    with pytest.raises(DirtyCheckoutError):
        run(
            broker.repo_sync(
                "alpha",
                "agent_to_source",
                target_ref="main",
                switch_to_target=True,
            )
        )
    out = run(
        broker.repo_sync(
            "alpha",
            "agent_to_source",
            target_ref="main",
            switch_to_target=True,
            dirty="preserve",
        )
    )
    assert out["pre_setup_branch"] == "main--pre-setup"
    assert sha(src, "main--pre-setup")
    run(broker.shutdown())


# -- checkout selection / busy guard ------------------------------------


def test_sync_worktree_checkout(tmp_path, homes, repos):
    src, agent = repos["src"], repos["agent"]
    wt = agent.parent / "alpha-2"
    git(agent, "worktree", "add", "-b", "side", str(wt))
    commit(src, "two.txt", "main user commit\n")
    broker = make_broker(tmp_path, homes, src)
    # `main` stays checked out in the MAIN worktree — moving it from
    # alpha-2 must refuse.
    with pytest.raises(RepoError) as ei:
        run(
            broker.repo_sync(
                "alpha", "source_to_agent", checkout="alpha-2"
            )
        )
    assert ei.value.details["code"] == "branch_checked_out"
    # Sync the source branch into the worktree's own `side` instead —
    # named refs, no branch matching assumed.
    out = run(
        broker.repo_sync(
            "alpha",
            "source_to_agent",
            source_ref="main",
            target_ref="side",
            checkout="alpha-2",
        )
    )
    assert out["target"]["ref"] == "side"
    assert sha(wt, "side") == sha(src, "main")
    # Unverified checkout names fail.
    with pytest.raises(BlueError, match="not a verified worktree"):
        run(
            broker.repo_sync(
                "alpha", "source_to_agent", checkout="alpha-9"
            )
        )
    run(broker.shutdown())


def test_sync_busy_checkout_refused(tmp_path, homes, repos):
    agent = repos["agent"]
    broker = make_broker(tmp_path, homes, repos["src"])
    blue_id = run(
        broker.create_session(
            cwd=str(agent), agent="devin", prompt="hi"
        )
    )
    # FakeSession is idle between turns — mark a live turn so the
    # checkout is provably busy.
    sess = broker._entries[blue_id].session
    sess.status = "running"
    with pytest.raises(RepoError) as ei:
        run(broker.repo_sync("alpha", "source_to_agent"))
    assert ei.value.details["code"] == "checkout_busy"
    assert ei.value.status == 409
    run(broker.shutdown())


# -- repo_branch ---------------------------------------------------------


def test_repo_branch_list_create_checkout(tmp_path, homes, repos):
    agent = repos["agent"]
    broker = make_broker(tmp_path, homes, repos["src"])
    out = run(broker.repo_branch("alpha", "list"))
    names = [b["name"] for b in out["branches"]]
    assert "main" in names
    assert out["current"] == "main"
    out = run(broker.repo_branch("alpha", "create", branch="feat"))
    assert out["current"] == "main"  # create does not switch
    assert "feat" in [b["name"] for b in out["branches"]]
    out = run(
        broker.repo_branch("alpha", "checkout", branch="feat")
    )
    assert out["current"] == "feat"
    assert branch(agent) == "feat"
    run(broker.shutdown())


def test_repo_branch_guards(tmp_path, homes, repos):
    agent = repos["agent"]
    broker = make_broker(tmp_path, homes, repos["src"])
    # Existing branch -> structured conflict.
    with pytest.raises(RepoError) as ei:
        run(broker.repo_branch("alpha", "create", branch="main"))
    assert ei.value.details["code"] == "branch_exists"
    # Missing branch arg / unknown start_ref / unknown branch.
    with pytest.raises(BlueError, match="requires branch"):
        run(broker.repo_branch("alpha", "checkout"))
    with pytest.raises(RepoError) as ei:
        run(
            broker.repo_branch(
                "alpha", "create", branch="x", start_ref="nope"
            )
        )
    assert ei.value.details["code"] == "missing_source_ref"
    with pytest.raises(RepoError) as ei:
        run(broker.repo_branch("alpha", "checkout", branch="nope"))
    assert ei.value.details["code"] == "checkout_failed"
    # Dirty checkout refuses a switch, preserve snapshots it.
    (agent / "file.txt").write_text("dirty\n")
    with pytest.raises(DirtyCheckoutError):
        run(broker.repo_branch("alpha", "checkout", branch="main"))
    out = run(
        broker.repo_branch(
            "alpha", "checkout", branch="main", dirty="preserve"
        )
    )
    assert out["pre_setup_branch"] == "main--pre-setup"
    assert out["current"] == "main"
    run(broker.shutdown())


def test_repo_branch_busy_refused(tmp_path, homes, repos):
    agent = repos["agent"]
    broker = make_broker(tmp_path, homes, repos["src"])
    blue_id = run(
        broker.create_session(
            cwd=str(agent), agent="devin", prompt="hi"
        )
    )
    broker._entries[blue_id].session.status = "running"
    with pytest.raises(RepoError) as ei:
        run(broker.repo_branch("alpha", "list"))
    assert ei.value.details["code"] == "checkout_busy"
    run(broker.shutdown())


def _side_branch(agent, name, file):
    git(agent, "checkout", "-b", name)
    head = commit(agent, file, f"{name}\n")
    git(agent, "checkout", "main")
    return head


def test_repo_branch_unmerged_reports_ahead(tmp_path, homes, repos):
    agent = repos["agent"]
    broker = make_broker(tmp_path, homes, repos["src"])
    out = run(broker.repo_branch("alpha", "unmerged"))
    assert out["default"] == "main"
    assert out["unmerged"] == []
    _side_branch(agent, "feat", "f.txt")
    out = run(broker.repo_branch("alpha", "unmerged"))
    assert out["unmerged"] == ["feat"]
    # Merged tips, defaults and parked refs never flag.
    git(agent, "merge", "--ff-only", "feat")
    git(agent, "checkout", "-b", "DELETEME--stale")
    commit(agent, "s.txt", "stale\n")
    git(agent, "checkout", "main")
    out = run(broker.repo_branch("alpha", "unmerged"))
    assert out["unmerged"] == []
    run(broker.shutdown())


def test_repo_branch_archive_renames_and_unflags(
    tmp_path, homes, repos
):
    agent = repos["agent"]
    broker = make_broker(tmp_path, homes, repos["src"])
    head = _side_branch(agent, "feat", "f.txt")
    out = run(broker.repo_branch("alpha", "archive", branch="feat"))
    assert out["archived"] == [{"from": "feat", "to": "archive/feat"}]
    # Parked, never deleted — the tip stays reachable.
    assert sha(agent, "refs/heads/archive/feat") == head
    names = [b["name"] for b in out["branches"]]
    assert "feat" not in names
    assert "archive/feat" in names
    out = run(broker.repo_branch("alpha", "unmerged"))
    assert out["unmerged"] == []
    run(broker.shutdown())


def test_repo_branch_archive_all_unmerged(tmp_path, homes, repos):
    agent = repos["agent"]
    broker = make_broker(tmp_path, homes, repos["src"])
    _side_branch(agent, "feat-one", "a.txt")
    _side_branch(agent, "feat-two", "b.txt")
    git(agent, "checkout", "-b", "DELETEME--stale")
    commit(agent, "s.txt", "stale\n")
    git(agent, "checkout", "main")
    git(agent, "branch", "done", "main")  # merged — untouched
    out = run(
        broker.repo_branch("alpha", "archive", all_unmerged=True)
    )
    assert out["unmerged"] == ["feat-one", "feat-two"]
    assert out["archived"] == [
        {"from": "feat-one", "to": "archive/feat-one"},
        {"from": "feat-two", "to": "archive/feat-two"},
    ]
    names = [b["name"] for b in out["branches"]]
    assert "DELETEME--stale" in names
    assert "done" in names
    out = run(broker.repo_branch("alpha", "unmerged"))
    assert out["unmerged"] == []
    # A pre-existing archive/<n> collision skips, never clobbers.
    git(agent, "branch", "archive/feat-x", "main")
    _side_branch(agent, "feat-x", "x.txt")
    out = run(
        broker.repo_branch("alpha", "archive", all_unmerged=True)
    )
    assert out["skipped"] == [
        {"branch": "feat-x", "reason": "archive/feat-x exists"}
    ]
    assert sha(agent, "refs/heads/archive/feat-x") == sha(
        agent, "main"
    )
    run(broker.shutdown())


def test_repo_branch_archive_guards(tmp_path, homes, repos):
    broker = make_broker(tmp_path, homes, repos["src"])
    with pytest.raises(BlueError, match="requires branch"):
        run(broker.repo_branch("alpha", "archive"))
    with pytest.raises(RepoError) as ei:
        run(broker.repo_branch("alpha", "archive", branch="main"))
    assert ei.value.details["code"] == "default_branch"
    with pytest.raises(RepoError) as ei:
        run(broker.repo_branch("alpha", "archive", branch="nope"))
    assert ei.value.details["code"] == "unknown_branch"
    with pytest.raises(RepoError) as ei:
        run(
            broker.repo_branch(
                "alpha", "archive", branch="DELETEME--x"
            )
        )
    assert ei.value.details["code"] == "already_archived"
    run(broker.shutdown())


def test_repo_branch_cleanup_lands_on_default_and_prunes_merged(
    tmp_path, homes, repos
):
    """Post-merge housekeeping: the checkout lands back on the
    synced default and merged LOCAL branches drop — the source
    repo's own refs are never touched."""
    src, agent = repos["src"], repos["agent"]
    # feat is published namespaced and merged into the source's
    # default; wip stays unmerged; ghost does not exist locally.
    _side_branch(agent, "feat", "f.txt")
    git(
        agent, "push", "--quiet",
        str(src), "feat:refs/heads/work/feat",
    )
    git(src, "merge", "--ff-only", "work/feat")
    _side_branch(agent, "wip", "w.txt")
    git(agent, "checkout", "feat")  # land-on-default proof
    broker = make_broker(tmp_path, homes, src)
    out = run(
        broker.repo_branch(
            "alpha", "cleanup", branches=["feat", "wip", "ghost"]
        )
    )
    assert out["default"] == "main"
    assert out["deleted"] == ["feat"]
    skipped = {s["branch"]: s["reason"] for s in out["skipped"]}
    assert "not merged" in skipped["wip"]
    assert skipped["ghost"] == "no local ref"
    assert branch(agent) == "main"
    assert sha(agent, "main") == sha(src, "main")
    # LOCAL only — the store keeps the namespaced record.
    assert sha(src, "refs/heads/work/feat") == sha(src, "main")
    names = [b["name"] for b in out["branches"]]
    assert "feat" not in names
    assert "wip" in names
    run(broker.shutdown())


def test_repo_branch_cleanup_busy_refused(tmp_path, homes, repos):
    agent = repos["agent"]
    broker = make_broker(tmp_path, homes, repos["src"])
    blue_id = run(
        broker.create_session(
            cwd=str(agent), agent="devin", prompt="hi"
        )
    )
    broker._entries[blue_id].session.status = "running"
    with pytest.raises(RepoError) as ei:
        run(broker.repo_branch("alpha", "cleanup", branches=["x"]))
    assert ei.value.details["code"] == "checkout_busy"
    run(broker.shutdown())


def test_agent_to_source_post_merge_cleanup(tmp_path, homes, repos):
    """A publish that lands on the source's default leaves the
    checkout on the synced default with the pushed branch dropped
    — LOCAL only; the store keeps main + every namespaced ref."""
    src, agent = repos["src"], repos["agent"]
    git(agent, "checkout", "-b", "plan/one")
    new = commit(agent, "plan.txt", "plan work\n")
    broker = make_broker(tmp_path, homes, src)
    out = run(
        broker.repo_sync(
            "alpha",
            "agent_to_source",
            source_ref="plan/one",
            target_ref="main",
            switch_to_target=True,
        )
    )
    assert sha(src, "main") == new
    pm = out["post_merge"]
    assert pm["default"] == "main"
    assert pm["deleted"] == ["plan/one"]
    assert branch(agent) == "main"
    assert sha(agent, "main") == new
    names = git(
        agent, "for-each-ref", "--format=%(refname:short)",
        "refs/heads",
    ).stdout.split()
    assert "plan/one" not in names
    run(broker.shutdown())


def test_worktree_base_namespaced_store_ref(tmp_path, homes, repos):
    """`from`-mode base probing falls through to the namespaced
    store form: refs/heads/<base> -> origin/<base> ->
    origin/<agent_user>/<base> — where finished-branch publishes
    live."""
    src, agent = repos["src"], repos["agent"]
    git(src, "branch", "work/feat", "main")
    tip = sha(src, "work/feat")
    # The agent's fetch of the store lands it as a remote-tracking
    # ref (origin is unreachable in this fixture — seed directly).
    git(agent, "update-ref", "refs/remotes/origin/work/feat", tip)
    broker = make_broker(tmp_path, homes, src)
    lc = run(broker._resolve_lifecycle("devin", str(agent)))
    lc.branch_mode = "from"
    lc.branch_base = "feat"
    lc.branch_fetch = False
    assert run(broker._resolve_worktree_base(lc)) == "origin/work/feat"
    run(broker.shutdown())


# -- group-perm drift ------------------------------------------------------


def test_repo_status_reports_and_repairs_perm_drift(
    tmp_path, homes, repos, agent_group
):
    """A degraded checkout (caller-side writes under a restrictive
    umask) is counted in repo_status' perms field; the bookkeeping
    fetch then re-asserts the model, so a second look is clean."""
    agent = repos["agent"]
    (agent / "file.txt").chmod(0o600)
    broker = make_broker(tmp_path, homes, repos["src"])
    st = run(broker.repo_status("alpha"))
    perms = st["checkouts"][0]["perms"]
    assert perms["missing_group_write"] >= 1
    assert st["perms"]["missing_group_write"] >= 1  # flat mirror
    st = run(broker.repo_status("alpha"))
    assert st["checkouts"][0]["perms"]["missing_group_write"] == 0
    run(broker.shutdown())


def test_repo_perms_reach_linked_worktree_common_dir(
    tmp_path, homes, repos, agent_group
):
    """A linked worktree's `.git` is a FILE — the shared object/ref
    store lives in the main checkout's `.git`, and _repo_perms must
    reach it through the common dir."""
    agent = repos["agent"]
    wt = agent.parent / "alpha-2"
    git(agent, "worktree", "add", "-b", "side", str(wt))
    common = git(wt, "rev-parse", "--git-common-dir").stdout.strip()
    common = Path(common if os.path.isabs(common) else wt / common)
    victim = common / "HEAD"
    victim.chmod(0o600)
    assert not victim.stat().st_mode & 0o020
    broker = make_broker(tmp_path, homes, repos["src"])
    run(broker._repo_perms(wt, "work"))
    assert victim.stat().st_mode & 0o020
    run(broker.shutdown())


# -- project_provision ---------------------------------------------------


def test_provision_project_runs_lifecycle(tmp_path, homes, repos):
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    capture = tmp_path / "capture.txt"
    su = scripts_dir / "su.sh"
    su.write_text(
        '#!/bin/bash\necho "user:$AGENT_USER" >> "'
        + str(capture)
        + '"\n'
    )
    sp = scripts_dir / "sp.sh"
    sp.write_text(
        '#!/bin/bash\necho "proj:$PROJECT_NAME:$REPO_SOURCE" >> "'
        + str(capture)
        + '"\n'
    )
    import shutil

    shutil.rmtree(repos["agent"])
    broker = make_agent_broker(
        tmp_path,
        homes,
        users=users_cfg(repos["src"]),
        scripts={"setup_user": str(su), "setup_project": str(sp)},
    )
    out = run(broker.provision_project("alpha"))
    assert out["project"] == "alpha"
    assert out["steps"] == ["setup_user", "setup_project"]
    # setup_user runs once per backend (the AGENT_BACKEND env
    # contract) — provisioning preps the user for every backend.
    assert [r["rc"] for r in out["results"]] == [0, 0, 0, 0, 0]
    lines = capture.read_text().splitlines()
    for i in range(4):
        assert lines[i] == "user:work"
    assert lines[4].startswith("proj:alpha:")
    # One step only.
    out = run(broker.provision_project("alpha", steps=["setup_user"]))
    assert out["steps"] == ["setup_user"]
    # Rejects worktree names + bad steps.
    with pytest.raises(BlueError, match="main checkout only"):
        run(broker.provision_project("alpha", checkout="alpha-2"))
    with pytest.raises(BlueError, match="invalid provision step"):
        run(broker.provision_project("alpha", steps=["setup_plan"]))
    run(broker.shutdown())


def test_provision_project_lifecycle_failure(tmp_path, homes, repos):
    bad = tmp_path / "bad.sh"
    bad.write_text("#!/bin/bash\nexit 3\n")
    broker = make_agent_broker(
        tmp_path,
        homes,
        users=users_cfg(repos["src"]),
        scripts={"setup_user": str(bad)},
    )
    from blue_agent.agent_users import LifecycleError

    with pytest.raises(LifecycleError) as ei:
        run(broker.provision_project("alpha", steps=["setup_user"]))
    assert ei.value.details["code"] == "lifecycle_failed"
    assert ei.value.details["rc"] == 3
    run(broker.shutdown())


# -- empty-source bootstrap --------------------------------------------------


def packaged_scripts():
    """Bare script names resolve repo-relative — the same packaged
    lifecycle scripts production runs."""
    return {"setup_project": "scripts/setup_project.sh"}


@pytest.fixture
def agent_group(monkeypatch):
    """setup_project.sh's chgrp pass needs a real group — point
    AGENT_GROUP at the test user's own primary group."""
    monkeypatch.setenv(
        "AGENT_GROUP", grp.getgrgid(os.getgid()).gr_name
    )


def test_provision_bootstraps_empty_local_source(
    tmp_path, homes, agent_group
):
    """`git init` with no commits: project_provision seeds a lone
    .gitignore commit, the clone lands on `main`, and the repo tools
    resolve `main` with no explicit refs."""
    src = tmp_path / "src"
    src.mkdir()
    git(src, "init", "-b", "main")
    (src / "notes.txt").write_text("keep me untracked\n")
    broker = make_agent_broker(
        tmp_path, homes, users=users_cfg(src), scripts=packaged_scripts()
    )
    out = run(broker.provision_project("alpha"))
    assert out["results"][-1]["rc"] == 0
    # Exactly one bootstrap commit containing only .gitignore; the
    # unrelated untracked file is untouched.
    assert git(src, "log", "--format=%s").stdout.splitlines() == [
        "Initialize repository"
    ]
    assert git(
        src, "ls-tree", "--name-only", "HEAD"
    ).stdout.split() == [".gitignore"]
    assert git(src, "status", "--porcelain").stdout.strip() == (
        "?? notes.txt"
    )
    # Untracked leftovers make the source worktree "dirty" for the
    # sync guards below — drop it now that survival is proven.
    (src / "notes.txt").unlink()
    agent = project_dir(homes)
    assert (
        git(agent, "symbolic-ref", "--short", "HEAD").stdout.strip()
        == "main"
    )
    assert sha(agent) == sha(src)
    # repo_status resolves source_ref=main on its own and reports both
    # repos born.
    st = run(broker.repo_status("alpha"))
    assert st["source"]["branch"] == "main"
    assert st["source"]["unborn"] is False
    assert st["unborn"] is False
    comp = st["comparison"]
    assert comp["source_ref"] == "main"
    assert comp["target_ref"] == "main"
    assert comp["ahead"] == 0 and comp["behind"] == 0
    # source_to_agent works with no explicit refs.
    new = commit(src, "two.txt", "main user commit\n")
    out = run(broker.repo_sync("alpha", "source_to_agent"))
    assert out["source"]["ref"] == "main"
    assert sha(agent, "main") == new
    # agent_to_source keeps the namespaced default.
    tip = commit(agent, "agent.txt", "agent work\n")
    out = run(broker.repo_sync("alpha", "agent_to_source"))
    assert out["target"]["ref"] == "work/main"
    assert sha(src, "refs/heads/work/main") == tip
    assert sha(src, "main") != tip
    # The source's checked-out main moves only via the explicit path.
    with pytest.raises(RepoError) as ei:
        run(
            broker.repo_sync(
                "alpha", "agent_to_source", target_ref="main"
            )
        )
    assert ei.value.details["code"] == "branch_checked_out"
    out = run(
        broker.repo_sync(
            "alpha",
            "agent_to_source",
            target_ref="main",
            switch_to_target=True,
        )
    )
    assert out["switched"] is True
    assert sha(src, "main") == tip
    run(broker.shutdown())


def test_provision_url_source_pins_origin_to_source(
    tmp_path, homes, agent_group
):
    """A URL `repo:` source: setup_project's clone lands origin on
    the source URL itself and the explicit `remote set-url` pin keeps
    it there — origin IS the canonical store, no second remote."""
    src = seed_repo(tmp_path / "src")
    url = src.resolve().as_uri()      # file:// form exercises the
                                      # remote-URL clone branch
    broker = make_agent_broker(
        tmp_path, homes, users=users_cfg(url),
        scripts=packaged_scripts(),
    )
    out = run(broker.provision_project("alpha"))
    assert out["results"][-1]["rc"] == 0
    agent = project_dir(homes)
    assert (
        git(agent, "remote", "get-url", "origin").stdout.strip() == url
    )
    run(broker.shutdown())


def test_unborn_source_status_and_checked_out_error(
    tmp_path, homes, agent_group, monkeypatch
):
    """BOOTSTRAP_EMPTY_REPO=0: source and clone stay unborn —
    repo_status marks them, and a direct sync at the checked-out
    unborn branch answers branch_checked_out, not push_failed."""
    monkeypatch.setenv("BOOTSTRAP_EMPTY_REPO", "0")
    src = tmp_path / "src"
    src.mkdir()
    git(src, "init", "-b", "main")
    broker = make_agent_broker(
        tmp_path, homes, users=users_cfg(src), scripts=packaged_scripts()
    )
    run(broker.provision_project("alpha"))
    agent = project_dir(homes)
    st = run(broker.repo_status("alpha"))
    assert st["source"]["unborn"] is True
    assert st["source"]["branch"] == "main"
    assert st["source"]["head"] is None
    assert st["checkouts"][0]["unborn"] is True
    assert st["checkouts"][0]["branch"] == "main"
    assert st["unborn"] is True
    # No ref exists to default to — the unborn flag is the reason.
    assert st["comparison"]["source_ref"] is None
    tip = commit(agent, "agent.txt", "agent work\n")
    with pytest.raises(RepoError) as ei:
        run(
            broker.repo_sync(
                "alpha", "agent_to_source", target_ref="main"
            )
        )
    assert ei.value.details["code"] == "branch_checked_out"
    assert ei.value.status == 409
    # The explicit switch_to_target path still lands the commit.
    out = run(
        broker.repo_sync(
            "alpha",
            "agent_to_source",
            target_ref="main",
            switch_to_target=True,
        )
    )
    assert out["switched"] is True
    assert sha(src, "main") == tip
    run(broker.shutdown())


def test_provision_leaves_seeded_local_source_untouched(
    tmp_path, homes, agent_group
):
    src = seed_repo(tmp_path / "src")
    before = git(src, "log", "--format=%s").stdout
    broker = make_agent_broker(
        tmp_path, homes, users=users_cfg(src), scripts=packaged_scripts()
    )
    out = run(broker.provision_project("alpha"))
    assert out["results"][-1]["rc"] == 0
    assert "Initialize repository" not in before
    assert git(src, "log", "--format=%s").stdout == before
    assert sha(project_dir(homes)) == sha(src)
    run(broker.shutdown())


def test_provision_never_touches_remote_url_source(
    tmp_path, homes, agent_group
):
    """A URL source is cloned as-is — an empty remote is never
    bootstrapped (the local-path arm does not match)."""
    src = tmp_path / "src"
    src.mkdir()
    git(src, "init", "-b", "main")
    users = {
        "work": {
            "path": "~/projects",
            "projects": {"alpha": {"repo": f"file://{src}"}},
        }
    }
    broker = make_agent_broker(
        tmp_path, homes, users=users, scripts=packaged_scripts()
    )
    out = run(broker.provision_project("alpha"))
    assert out["results"][-1]["rc"] == 0
    # Still unborn, no bootstrap commit, no planted .gitignore.
    assert git(src, "rev-parse", "--verify", "HEAD", check=False).returncode != 0
    assert not (src / ".gitignore").exists()
    st = run(broker.repo_status("alpha"))
    assert st["source"]["local"] is False
    assert st["checkouts"][0]["unborn"] is True
    run(broker.shutdown())


def test_provision_nonrepo_local_source_not_seeded(
    tmp_path, homes, agent_group
):
    """A local path that isn't a repo fails at clone — bootstrap never
    plants a .gitignore in arbitrary directories."""
    plain = tmp_path / "plain"
    plain.mkdir()
    users = {
        "work": {
            "path": "~/projects",
            "projects": {"alpha": {"repo": str(plain)}},
        }
    }
    broker = make_agent_broker(
        tmp_path, homes, users=users, scripts=packaged_scripts()
    )
    with pytest.raises(Exception):
        run(broker.provision_project("alpha"))
    assert not (plain / ".gitignore").exists()
    assert not (plain / ".git").exists()
    run(broker.shutdown())
