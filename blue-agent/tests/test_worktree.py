"""Worktree dispatch (`worktree="auto"`): allocation, reuse, suffix
collision, containment via `git worktree list`, the `current`->`from`
remap, include_worktrees journal union, and capability advertising.

Uses REAL git repos under tmp dirs (the broker shells out to git), with
FakeSession backends — a session with auto_finish=False stays "running"
and thus marks its checkout busy.
"""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blue_agent.broker import BlueBroker, BlueError
from blue_agent.journal import JournalStore, SessionIndex, journal_path

from test_agent_users import agent_users_cfg, fake_homes, project_dir  # noqa: F401
from test_broker import FakeSession, make_broker  # noqa: F401


def worktree_users(tmp_path, *, alpha_repo="https://x.invalid/alpha.git"):
    """agent_users_cfg with URL-shaped repos — `new` dispatches keep
    the origin-based base resolution the existing tests exercise. Pass
    a real local path as ``alpha_repo`` for the local-source variants
    (beta shares it, as in the base fixture)."""
    users = agent_users_cfg(tmp_path)
    users["work"]["projects"]["alpha"]["repo"] = alpha_repo
    users["work"]["projects"]["beta"]["repo"] = alpha_repo
    users["work"]["projects"]["gamma"]["repo"] = (
        "https://x.invalid/gamma.git"
    )
    return users


def make_wt_broker(tmp_path, homes, *, auto_finish=True, users=None):
    FakeSession.instances = []
    index = SessionIndex(tmp_path / "state" / "index.json")
    factories = {
        "devin": lambda blue_id, store, **fkw: FakeSession(
            blue_id, store, auto_finish=auto_finish,
            adapter=fkw.get("event_adapter"),
        )
    }
    return BlueBroker(
        index=index,
        session_factories=factories,
        agent_users=users or worktree_users(tmp_path),
        agent_user_scripts={},
        devin_path="/opt/devin/bin/devin",
    )


_LOOP = asyncio.new_event_loop()


def run(coro):
    return _LOOP.run_until_complete(coro)


def git(*a, check=True):
    return subprocess.run(
        ["git", *a], capture_output=True, text=True, check=check
    )


def git_repo(path: Path) -> Path:
    """A real git checkout with one commit on `main`."""
    path.mkdir(parents=True, exist_ok=True)
    git("-C", str(path), "init")
    git("-C", str(path), "symbolic-ref", "HEAD", "refs/heads/main")
    git(
        "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t",
        "commit", "--allow-empty", "-m", "init",
    )
    return path


def git_repo_with_origin(path: Path, remote: Path) -> Path:
    """git_repo + a bare `origin` remote tracking `main`."""
    remote.mkdir(parents=True, exist_ok=True)
    git("-C", str(remote), "init", "--bare")
    git_repo(path)
    git("-C", str(path), "remote", "add", "origin", str(remote))
    git("-C", str(path), "push", "-u", "origin", "main")
    git("-C", str(path), "fetch", "origin")
    return path


def commit_empty(path, msg):
    git(
        "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t",
        "commit", "--allow-empty", "-m", msg,
    )


def advance_remote_only(path, msg="upstream work"):
    """Commit on a throwaway branch and push it over remote `main`,
    leaving local `main` one commit behind."""
    git("-C", str(path), "checkout", "-b", "_wip")
    commit_empty(path, msg)
    sha = head_sha(path)
    git("-C", str(path), "push", "origin", "_wip:main")
    git("-C", str(path), "checkout", "main")
    git("-C", str(path), "branch", "-D", "_wip")
    git("-C", str(path), "fetch", "origin")
    return sha


def head_sha(path: Path) -> str:
    return git("-C", str(path), "rev-parse", "HEAD").stdout.strip()


def ref_sha(path: Path, ref: str) -> str:
    return git("-C", str(path), "rev-parse", ref).stdout.strip()


def header_of(cwd, blue_id):
    path = journal_path(cwd, "devin", blue_id)
    return json.loads(path.read_text().splitlines()[0])


def session_of(blue_id):
    return next(s for s in FakeSession.instances if s.sid == blue_id)


def test_worktree_main_free_stays_on_main(tmp_path, fake_homes):
    broker = make_wt_broker(tmp_path, fake_homes, auto_finish=False)
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo(pcwd)
    blue_id = run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="hi", worktree="auto"
        )
    )
    st = run(broker.status(blue_id))
    assert st["cwd"] == str(pcwd)
    assert not (pcwd.parent / "alpha-1").exists()
    run(broker.shutdown())


def test_worktree_allocates_sibling_on_busy_main(tmp_path, fake_homes):
    broker = make_wt_broker(tmp_path, fake_homes, auto_finish=False)
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo(pcwd)
    run(broker.create_session(cwd=cwd, agent="devin", prompt="one"))
    wt = pcwd.parent / "alpha-1"
    id2 = run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="two", worktree="auto"
        )
    )
    assert (wt / ".git").exists()  # real worktree checkout
    st = run(broker.status(id2))
    assert st["cwd"] == str(wt)
    header = header_of(str(wt), id2)
    assert header["setup"]["worktree"] == "auto"
    assert header["setup"]["checkout"] == str(wt)
    # Born detached at the default branch tip.
    assert head_sha(wt) == head_sha(pcwd)
    run(broker.shutdown())


def test_worktree_allocates_next_suffix_when_sibling_busy(
    tmp_path, fake_homes
):
    broker = make_wt_broker(tmp_path, fake_homes, auto_finish=False)
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo(pcwd)
    run(broker.create_session(cwd=cwd, agent="devin", prompt="one"))
    run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="two", worktree="auto"
        )
    )
    id3 = run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="three", worktree="auto"
        )
    )
    wt2 = pcwd.parent / "alpha-2"
    assert run(broker.status(id3))["cwd"] == str(wt2)
    assert (wt2 / ".git").exists()
    run(broker.shutdown())


def test_worktree_reuses_idle_sibling(tmp_path, fake_homes):
    broker = make_wt_broker(tmp_path, fake_homes, auto_finish=False)
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo(pcwd)
    run(broker.create_session(cwd=cwd, agent="devin", prompt="one"))
    id2 = run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="two", worktree="auto"
        )
    )
    # alpha-1's session goes idle -> the worktree is reusable.
    session_of(id2).finish()
    id3 = run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="three", worktree="auto"
        )
    )
    wt = pcwd.parent / "alpha-1"
    assert run(broker.status(id3))["cwd"] == str(wt)
    assert not (pcwd.parent / "alpha-2").exists()
    run(broker.shutdown())


def test_worktree_skips_non_worktree_suffix(tmp_path, fake_homes):
    broker = make_wt_broker(tmp_path, fake_homes, auto_finish=False)
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo(pcwd)
    # A plain dir named alpha-1 collides but is NOT a repo worktree.
    (pcwd.parent / "alpha-1").mkdir()
    run(broker.create_session(cwd=cwd, agent="devin", prompt="one"))
    id2 = run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="two", worktree="auto"
        )
    )
    wt2 = pcwd.parent / "alpha-2"
    assert run(broker.status(id2))["cwd"] == str(wt2)
    assert not (pcwd.parent / "alpha-1" / ".git").exists()
    run(broker.shutdown())


def test_worktree_base_remote_ahead_uses_origin(tmp_path, fake_homes):
    """`new` mode: origin/main ahead of local main -> the worktree is
    born at the REMOTE tip, not the stale local branch."""
    broker = make_wt_broker(tmp_path, fake_homes, auto_finish=False)
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo_with_origin(pcwd, tmp_path / "remote.git")
    remote_sha = advance_remote_only(pcwd)
    assert head_sha(pcwd) != remote_sha  # local main behind

    run(broker.create_session(cwd=cwd, agent="devin", prompt="one"))
    id2 = run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="two", worktree="auto"
        )
    )
    wt = pcwd.parent / "alpha-1"
    assert head_sha(wt) == remote_sha
    run(broker.shutdown())


def test_worktree_base_local_ahead_pushes_first(tmp_path, fake_homes):
    """`new` mode: local main ahead of origin -> pushed first, then
    the worktree is born at the (now shared) tip."""
    broker = make_wt_broker(tmp_path, fake_homes, auto_finish=False)
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    remote = tmp_path / "remote.git"
    git_repo_with_origin(pcwd, remote)
    commit_empty(pcwd, "unpushed local work")
    local_sha = head_sha(pcwd)
    assert ref_sha(remote, "main") != local_sha

    run(broker.create_session(cwd=cwd, agent="devin", prompt="one"))
    id2 = run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="two", worktree="auto"
        )
    )
    wt = pcwd.parent / "alpha-1"
    assert ref_sha(remote, "main") == local_sha   # push landed
    assert head_sha(wt) == local_sha
    run(broker.shutdown())


def test_worktree_base_diverged_aborts(tmp_path, fake_homes):
    """Diverged local/remote -> dispatch fails; silently picking a
    side would hide the conflict (a push is rejected anyway)."""
    broker = make_wt_broker(tmp_path, fake_homes, auto_finish=False)
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo_with_origin(pcwd, tmp_path / "remote.git")
    advance_remote_only(pcwd)
    commit_empty(pcwd, "local-only work")  # 1 ahead, 1 behind

    run(broker.create_session(cwd=cwd, agent="devin", prompt="one"))
    with pytest.raises(BlueError, match="diverged"):
        run(
            broker.create_session(
                cwd=cwd, agent="devin", prompt="two", worktree="auto"
            )
        )
    run(broker.shutdown())


def test_worktree_base_push_failure_aborts(tmp_path, fake_homes):
    """Local ahead but the push can't land (unreachable/rejecting
    remote) -> dispatch fails rather than branching from the local
    ref silently."""
    broker = make_wt_broker(tmp_path, fake_homes, auto_finish=False)
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo_with_origin(pcwd, tmp_path / "remote.git")
    commit_empty(pcwd, "unpushed local work")
    git("-C", str(pcwd), "remote", "set-url", "origin",
        str(tmp_path / "gone.git"))

    run(broker.create_session(cwd=cwd, agent="devin", prompt="one"))
    with pytest.raises(BlueError, match="push failed"):
        run(
            broker.create_session(
                cwd=cwd, agent="devin", prompt="two", worktree="auto"
            )
        )
    run(broker.shutdown())


def test_worktree_base_local_source_uses_source_tip(
    tmp_path, fake_homes
):
    """`new` mode with a local-path repo source: the worktree is born
    at the SOURCE's checked-out branch tip — mirrored into
    refs/blue-agent/source/*, origin never consulted (unreachable
    here, and the checkout's own `main` is unrelated)."""
    src = git_repo(tmp_path / "src")
    broker = make_wt_broker(
        tmp_path, fake_homes, auto_finish=False,
        users=worktree_users(tmp_path, alpha_repo=str(src)),
    )
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo(pcwd)
    git("-C", str(pcwd), "remote", "add", "origin",
        str(tmp_path / "gone.git"))
    run(broker.create_session(cwd=cwd, agent="devin", prompt="one"))
    # Work lands on the source's main only — nothing origin could know.
    commit_empty(src, "source-only work")
    src_sha = head_sha(src)
    assert head_sha(pcwd) != src_sha

    id2 = run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="two", worktree="auto"
        )
    )
    wt = pcwd.parent / "alpha-1"
    assert head_sha(wt) == src_sha
    header = header_of(str(wt), id2)
    assert header["setup"]["worktree"] == "auto"
    run(broker.shutdown())


def test_worktree_base_local_source_missing_aborts(
    tmp_path, fake_homes
):
    """Configured local source gone from disk -> dispatch fails with a
    clear error, never a silent fallthrough to origin/local refs."""
    broker = make_wt_broker(
        tmp_path, fake_homes, auto_finish=False,
        users=worktree_users(
            tmp_path, alpha_repo=str(tmp_path / "gone")
        ),
    )
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo(pcwd)
    run(broker.create_session(cwd=cwd, agent="devin", prompt="one"))
    with pytest.raises(BlueError, match="does not exist"):
        run(
            broker.create_session(
                cwd=cwd, agent="devin", prompt="two", worktree="auto"
            )
        )
    run(broker.shutdown())


def test_worktree_base_local_source_fetch_disabled_uses_mirror(
    tmp_path, fake_homes
):
    """branch_fetch=0 + local source: no fetch; the cached mirror ref
    is the base — queued-chain semantics (base is a local ref)."""
    src = git_repo(tmp_path / "src")
    broker = make_wt_broker(
        tmp_path, fake_homes, auto_finish=False,
        users=worktree_users(tmp_path, alpha_repo=str(src)),
    )
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo(pcwd)
    # Pre-seed the mirror as a repo_status/repo_sync pass would.
    git("-C", str(pcwd), "fetch", "--quiet", str(src),
        "+refs/heads/*:refs/blue-agent/source/*")
    mirror_sha = ref_sha(pcwd, "refs/blue-agent/source/main")
    commit_empty(src, "never fetched")

    run(broker.create_session(cwd=cwd, agent="devin", prompt="one"))
    id2 = run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="two", worktree="auto",
            branch_fetch=False,
        )
    )
    wt = pcwd.parent / "alpha-1"
    assert head_sha(wt) == mirror_sha
    assert head_sha(wt) != head_sha(src)
    run(broker.shutdown())


def test_worktree_current_maps_to_from(tmp_path, fake_homes):
    """branch_mode=current on a spawned worktree = detached at main's
    HEAD + plan branch off it — remapped to `from` + the sha."""
    broker = make_wt_broker(tmp_path, fake_homes, auto_finish=False)
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo(pcwd)
    sha = head_sha(pcwd)
    run(broker.create_session(cwd=cwd, agent="devin", prompt="one"))
    id2 = run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="two", worktree="auto",
            branch_mode="current",
        )
    )
    wt = pcwd.parent / "alpha-1"
    assert head_sha(wt) == sha  # detached at main's commit
    spec = header_of(str(wt), id2)["setup"]
    assert spec["branch_mode"] == "from"
    assert spec["branch_base"] == sha
    run(broker.shutdown())


def test_worktree_interrupted_journal_not_busy(tmp_path, fake_homes):
    """A journal-derived `interrupted`/`unknown` state does not hold a
    checkout busy — provably-live only."""
    broker = make_wt_broker(tmp_path, fake_homes, auto_finish=False)
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo(pcwd)
    id1 = run(broker.create_session(cwd=cwd, agent="devin", prompt="one"))
    # Simulate a dead owner: live entry gone, journal ends mid-turn
    # (user_message with no terminal event -> "interrupted").
    broker._entries.pop(id1)
    id2 = run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="two", worktree="auto"
        )
    )
    assert run(broker.status(id2))["cwd"] == str(pcwd)
    run(broker.shutdown())


def test_worktree_journal_waiting_permission_counts_busy(
    tmp_path, fake_homes
):
    """Journal-derived `waiting_permission` (unresolved request) does
    mark the checkout busy even with no live entry."""
    broker = make_wt_broker(tmp_path, fake_homes, auto_finish=False)
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo(pcwd)
    id1 = run(broker.create_session(cwd=cwd, agent="devin", prompt="one"))
    session_of(id1).finish()
    broker._entries.pop(id1)
    store = JournalStore.open(journal_path(str(pcwd), "devin", id1))
    store.add_event(id1, "permission_request", {"request_id": "r1"})
    id2 = run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="two", worktree="auto"
        )
    )
    assert run(broker.status(id2))["cwd"] == str(pcwd.parent / "alpha-1")
    run(broker.shutdown())


def test_containment_accepts_verified_worktree(tmp_path, fake_homes):
    """A `<project>-N` dir that IS a worktree of the repo resolves to
    the project; re-attach after restart resolves it again."""
    broker = make_wt_broker(tmp_path, fake_homes, auto_finish=False)
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo(pcwd)
    wt = pcwd.parent / "alpha-1"
    git("-C", str(pcwd), "worktree", "add", "--detach", str(wt), "main")
    blue_id = run(
        broker.create_session(cwd=str(wt), agent="devin", prompt="hi")
    )
    assert run(broker.status(blue_id))["cwd"] == str(wt)
    run(broker.shutdown())
    # Fresh broker, same index + homes — re-attach must resolve the
    # worktree cwd through containment again (deterministic).
    FakeSession.instances = []
    broker2 = make_wt_broker(tmp_path, fake_homes)
    run(broker2.send(blue_id, "again"))
    run(broker2.shutdown())


def test_containment_rejects_fake_worktree_dir(tmp_path, fake_homes):
    """A `<project>-N` dir that exists but is NOT a repo worktree stays
    outside the boundary (names like `myproject-beta` are legit)."""
    broker = make_wt_broker(tmp_path, fake_homes, auto_finish=False)
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo(pcwd)
    fake_wt = pcwd.parent / "alpha-9"
    fake_wt.mkdir()
    with pytest.raises(BlueError, match="not inside any configured"):
        run(
            broker.create_session(
                cwd=str(fake_wt), agent="devin", prompt="hi"
            )
        )
    run(broker.shutdown())


def test_worktree_requires_agent_user_mode(tmp_path):
    broker, _ = make_broker(tmp_path)
    with pytest.raises(BlueError, match="requires agent-user mode"):
        run(
            broker.create_session(
                cwd=str(tmp_path), agent="devin", prompt="x",
                worktree="auto",
            )
        )
    run(broker.shutdown())


def test_worktree_invalid_value(tmp_path, fake_homes):
    broker = make_wt_broker(tmp_path, fake_homes)
    cwd = project_dir(fake_homes)
    git_repo(Path(cwd).resolve())
    with pytest.raises(BlueError, match="invalid worktree"):
        run(
            broker.create_session(
                cwd=cwd, agent="devin", prompt="x", worktree="yes"
            )
        )
    run(broker.shutdown())


def test_list_sessions_include_worktrees(tmp_path, fake_homes):
    broker = make_wt_broker(tmp_path, fake_homes, auto_finish=False)
    cwd = project_dir(fake_homes)
    pcwd = Path(cwd).resolve()
    git_repo(pcwd)
    id_main = run(
        broker.create_session(cwd=cwd, agent="devin", prompt="main")
    )
    id_wt = run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="wt", worktree="auto"
        )
    )
    wt = pcwd.parent / "alpha-1"
    # beta is a DECLARED project sharing the repo — its checkout is a
    # worktree too, but gets its own listing (no double-reporting).
    beta = Path(project_dir(fake_homes, name="beta")).resolve()
    git("-C", str(pcwd), "worktree", "add", "--detach", str(beta), "main")
    id_beta = run(
        broker.create_session(cwd=str(beta), agent="devin", prompt="b")
    )
    only_main = run(broker.list_sessions(cwd))
    assert {h["blue_id"] for h in only_main} == {id_main}
    union = run(broker.list_sessions(cwd, include_worktrees=True))
    by_id = {h["blue_id"]: h for h in union}
    assert set(by_id) == {id_main, id_wt}
    assert by_id[id_main]["checkout"] == str(pcwd)
    assert by_id[id_wt]["checkout"] == str(wt)
    assert id_beta not in by_id
    run(broker.shutdown())


def test_config_snapshot_advertises_worktree(tmp_path, fake_homes):
    broker = make_wt_broker(tmp_path, fake_homes)
    assert "worktree" in broker.config_snapshot()["capabilities"]
    run(broker.shutdown())
