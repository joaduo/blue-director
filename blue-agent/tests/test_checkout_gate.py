"""Tests for the clean-checkout gate: dirty probe, DirtyCheckoutError,
wipe/preserve remedies, current-mode warnings, and branch validation.

Uses real `git` checkouts — no script mocks for the gate itself (it
runs broker-side, before the lifecycle scripts)."""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blue_agent.broker import BlueError, DirtyCheckoutError
from blue_agent.journal import journal_path

from test_agent_users import (  # noqa: F401  (reuse)
    agent_users_cfg,
    make_agent_broker,
    project_dir,
)


_LOOP = asyncio.new_event_loop()


def run(coro):
    return _LOOP.run_until_complete(coro)


def git(repo, *args, check=True):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=check,
        capture_output=True,
        text=True,
    )


def seed_repo(path: Path) -> Path:
    """A real git checkout with one committed file on `main`."""
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", "main")
    (path / "file.txt").write_text("hello\n")
    git(path, "add", "file.txt")
    git(path, "-c", "user.email=t@t", "-c", "user.name=t",
        "commit", "-m", "init")
    return path


def make_dirty(path: Path) -> None:
    """Uncommitted changes: tracked edit + untracked file + contract
    dirs (.plans/, .plans-history/, .blue_agent/) and an untracked
    legacy plans/ which must NOT count."""
    (path / "file.txt").write_text("changed content\n")
    (path / "junk.txt").write_text("untracked\n")
    for d in (".plans", ".plans-history", "plans"):
        (path / d).mkdir(exist_ok=True)
        (path / d / "x.md").write_text("plan copy\n")
    (path / ".blue_agent").mkdir(exist_ok=True)
    (path / ".blue_agent" / "j").write_text("journal\n")


def dirty_paths(path: Path) -> list[str]:
    """Porcelain paths that count as dirty (contract dirs excluded)."""
    out = git(path, "status", "--porcelain", "-uall").stdout
    return [
        l[3:] for l in out.splitlines()
        if l[3:].split("/", 1)[0]
        not in (".plans", ".plans-history", "plans", ".blue_agent")
    ]


@pytest.fixture
def homes(monkeypatch, tmp_path):
    h = {
        "work": str(tmp_path / "work"),
        "worker": str(tmp_path / "worker"),
        "myuser": str(tmp_path / "myuser"),
    }
    monkeypatch.setattr("blue_agent.broker.agent_home", lambda u: h.get(u))
    monkeypatch.setattr(
        "blue_agent.agent_users.agent_home", lambda u: h.get(u)
    )
    return h


def test_dirty_checkout_blocks_plan_dispatch(tmp_path, homes):
    pdir = seed_repo(Path(project_dir(homes)))
    make_dirty(pdir)
    broker = make_agent_broker(tmp_path, homes)
    plan = tmp_path / "my-plan.md"
    plan.write_text("# p")
    with pytest.raises(DirtyCheckoutError) as ei:
        run(
            broker.create_session(
                cwd=str(pdir), agent="devin", prompt="go",
                plan_path=str(plan),
            )
        )
    d = ei.value.details
    assert d["code"] == "dirty_checkout"
    assert d["project"] == "alpha"
    assert d["branch"] == "main"
    assert d["files"] == 2              # file.txt + junk.txt — not the contract dirs
    assert d["bytes"] > 0
    assert d["large"] is False
    assert d["options"] == ["wipe", "preserve"]
    assert d["pre_setup_branch"] == "my-plan--pre-setup"
    # No session was created.
    assert not list(pdir.glob(".blue_agent/*/sessions/*.jsonl"))
    run(broker.shutdown())


def test_clean_checkout_passes_gate(tmp_path, homes):
    pdir = seed_repo(Path(project_dir(homes)))
    broker = make_agent_broker(tmp_path, homes)
    blue_id = run(
        broker.create_session(cwd=str(pdir), agent="devin", prompt="hi")
    )
    assert blue_id.startswith("devin-")
    run(broker.shutdown())


def test_pre_setup_wipe(tmp_path, homes):
    pdir = seed_repo(Path(project_dir(homes)))
    make_dirty(pdir)
    broker = make_agent_broker(tmp_path, homes)
    plan = tmp_path / "p.md"
    plan.write_text("# p")
    blue_id = run(
        broker.create_session(
            cwd=str(pdir), agent="devin", prompt="go",
            plan_path=str(plan), pre_setup="wipe",
        )
    )
    assert blue_id
    # Tracked change reverted, untracked removed, contract dirs survive.
    assert (pdir / "file.txt").read_text() == "hello\n"
    assert not (pdir / "junk.txt").exists()
    for d in (".plans", ".plans-history", "plans"):
        assert (pdir / d / "x.md").exists()
    assert dirty_paths(pdir) == []
    run(broker.shutdown())


def test_pre_setup_preserve(tmp_path, homes):
    pdir = seed_repo(Path(project_dir(homes)))
    make_dirty(pdir)
    broker = make_agent_broker(tmp_path, homes)
    plan = tmp_path / "my-plan.md"
    plan.write_text("# p")
    blue_id = run(
        broker.create_session(
            cwd=str(pdir), agent="devin", prompt="go",
            plan_path=str(plan), pre_setup="preserve",
        )
    )
    assert blue_id
    branches = git(pdir, "branch", "--list").stdout
    assert "my-plan--pre-setup" in branches
    # Back on main, worktree clean, snapshot commit holds the changes.
    assert git(pdir, "branch", "--show-current").stdout.strip() == "main"
    log = git(pdir, "log", "my-plan--pre-setup", "--oneline").stdout
    assert "pre-setup snapshot" in log
    assert git(
        pdir, "diff", "main", "my-plan--pre-setup", "--name-only"
    ).stdout.strip() != ""
    assert (pdir / "file.txt").read_text() == "hello\n"
    assert not (pdir / "junk.txt").exists()   # committed away on the snapshot branch
    for d in (".plans", ".plans-history", "plans"):
        assert (pdir / d / "x.md").exists()
    run(broker.shutdown())


def test_current_mode_dirty_warns_not_blocks(tmp_path, homes):
    pdir = seed_repo(Path(project_dir(homes)))
    make_dirty(pdir)
    broker = make_agent_broker(tmp_path, homes)
    plan = tmp_path / "p.md"
    plan.write_text("# p")
    blue_id = run(
        broker.create_session(
            cwd=str(pdir), agent="devin", prompt="go",
            plan_path=str(plan), branch_mode="current",
        )
    )
    st = run(broker.status(blue_id))
    assert len(st["warnings"]) == 1
    assert "uncommitted" in st["warnings"][0]
    header = json.loads(
        journal_path(pdir, "devin", blue_id).read_text().splitlines()[0]
    )
    assert len(header["warnings"]) == 1
    # The dirty files are still there — nothing was touched.
    assert (pdir / "junk.txt").exists()
    run(broker.shutdown())


def test_prompt_only_session_dirty_warns_not_blocks(tmp_path, homes):
    pdir = seed_repo(Path(project_dir(homes)))
    make_dirty(pdir)
    broker = make_agent_broker(tmp_path, homes)
    # No plan_path → no branch switch → warning instead of a hard block.
    blue_id = run(
        broker.create_session(cwd=str(pdir), agent="devin", prompt="hi")
    )
    st = run(broker.status(blue_id))
    assert len(st["warnings"]) == 1
    run(broker.shutdown())


def test_dirty_metric_is_diff_size_not_file_size(tmp_path, homes):
    """Editing a huge tracked file counts only the diff (no warning);
    a new >1 MiB untracked file triggers `large`."""
    pdir = seed_repo(Path(project_dir(homes)))
    # ~2 MiB multi-line text file + a real binary (NULs force binary
    # detection — a NUL-free blob is text and diffs whole lines).
    (pdir / "big.txt").write_text(
        "\n".join(f"line {i}" for i in range(200_000))
    )
    (pdir / "big.bin").write_bytes(b"\x00" * (2 * 1024 * 1024))
    git(pdir, "add", "big.txt", "big.bin")
    git(pdir, "-c", "user.email=t@t", "-c", "user.name=t",
        "commit", "-m", "big")
    broker = make_agent_broker(tmp_path, homes)

    # One-line edit on the 2 MiB text file + 1-byte edit on the
    # 2 MiB binary → tiny diff/stub → not `large`.
    lines = (pdir / "big.txt").read_text().splitlines()
    lines[100] = "edited"
    (pdir / "big.txt").write_text("\n".join(lines))
    with open(pdir / "big.bin", "r+b") as fh:
        fh.seek(0)
        fh.write(b"y")
    with pytest.raises(DirtyCheckoutError) as ei:
        run(
            broker.create_session(
                cwd=str(pdir), agent="devin", prompt="go",
                plan_path=str(tmp_path / "p.md"),
            )
        )
    probe = ei.value.details
    assert probe["files"] == 2
    assert probe["large"] is False

    # Clean again, then an untracked 2 MiB file → large.
    git(pdir, "checkout", "--", "big.txt", "big.bin")
    (pdir / "new.bin").write_bytes(b"z" * (2 * 1024 * 1024))
    with pytest.raises(DirtyCheckoutError) as ei2:
        run(
            broker.create_session(
                cwd=str(pdir), agent="devin", prompt="go",
                plan_path=str(tmp_path / "p.md"),
            )
        )
    assert ei2.value.details["large"] is True
    run(broker.shutdown())


def test_dispatch_option_validation(tmp_path, homes):
    broker = make_agent_broker(tmp_path, homes)
    cwd = project_dir(homes)
    plan = tmp_path / "p.md"
    plan.write_text("# p")

    with pytest.raises(BlueError, match="branch_mode"):
        run(
            broker.create_session(
                cwd=cwd, agent="devin", prompt="x",
                plan_path=str(plan), branch_mode="bogus",
            )
        )
    with pytest.raises(BlueError, match="branch_base"):
        run(
            broker.create_session(
                cwd=cwd, agent="devin", prompt="x",
                plan_path=str(plan), branch_mode="from",
            )
        )
    with pytest.raises(BlueError, match="pre_setup"):
        run(
            broker.create_session(
                cwd=cwd, agent="devin", prompt="x",
                plan_path=str(plan), pre_setup="nuke",
            )
        )
    with pytest.raises(BlueError, match="branch_fetch"):
        run(
            broker.create_session(
                cwd=cwd, agent="devin", prompt="x",
                plan_path=str(plan), branch_fetch="maybe",
            )
        )
    run(broker.shutdown())


def test_claude_needs_libexec_tooling_under_agent_users(
    tmp_path, homes
):
    """Claude dispatches DO route through agent_users now — but fail
    readiness (structured AgentBackendError) when the libexec
    shim/wrappers aren't installed, before any checkout mutation."""
    from blue_agent.broker import AgentBackendError

    broker = make_agent_broker(tmp_path, homes)
    with pytest.raises(AgentBackendError) as ei:
        run(
            broker.create_session(
                cwd=project_dir(homes), agent="claude", prompt="hi"
            )
        )
    assert ei.value.details["code"] == "agent_not_ready"
    assert ei.value.details["agent"] == "claude"
    run(broker.shutdown())


def test_branch_spec_recorded_in_journal_header(tmp_path, homes):
    pdir = Path(project_dir(homes))
    pdir.mkdir(parents=True)   # no .git → gate skips
    broker = make_agent_broker(tmp_path, homes)
    plan = tmp_path / "p.md"
    plan.write_text("# p")
    blue_id = run(
        broker.create_session(
            cwd=str(pdir), agent="devin", prompt="go",
            plan_path=str(plan), branch_mode="from",
            branch_base="develop", branch_name="feat-x",
            branch_fetch="false",
        )
    )
    header = json.loads(
        journal_path(pdir, "devin", blue_id).read_text().splitlines()[0]
    )
    assert header["setup"] == {
        "worktree": None,
        "checkout": str(pdir),
        "branch_mode": "from",
        "branch_base": "develop",
        "branch_name": "feat-x",
        "branch_fetch": False,
        "pre_setup": None,
    }
    run(broker.shutdown())


def test_secretary_home_skips_gate(tmp_path, homes):
    """kind: secretary-home is a live workspace — dirty by design, the
    gate never probes it (a normal project would 409 here)."""
    # Extend the fixture's homes in place — the patched agent_home
    # lookup captured this dict.
    homes["secretary-beta"] = str(tmp_path / "secretary-beta")
    users = {
        "secretary-beta": {
            "path": "~/projects",
            "projects": {
                "beta": {
                    "repo": "/src/secretary-home",
                    "branch": "beta",
                    "kind": "secretary-home",
                }
            },
        }
    }
    pdir = seed_repo(Path(homes["secretary-beta"]) / "projects" / "beta")
    make_dirty(pdir)
    broker = make_agent_broker(tmp_path, homes, users=users)
    plan = tmp_path / "p.md"
    plan.write_text("# p")
    # Would raise DirtyCheckoutError for a regular project
    # (branch_mode defaults to "new" on a plan dispatch).
    blue_id = run(
        broker.create_session(
            cwd=str(pdir), agent="devin", prompt="go",
            plan_path=str(plan),
        )
    )
    header = json.loads(
        journal_path(pdir, "devin", blue_id).read_text().splitlines()[0]
    )
    assert not header.get("warnings")
    run(broker.shutdown())


def test_tracked_legacy_plans_dir_counts_as_dirty(tmp_path, homes):
    """Only UNTRACKED legacy plans/ is tolerated — a project that
    tracks its own plans/ gets its edits counted like any file."""
    pdir = seed_repo(Path(project_dir(homes)))
    (pdir / "plans").mkdir()
    (pdir / "plans" / "roadmap.md").write_text("v1\n")
    git(pdir, "add", "plans")
    git(pdir, "-c", "user.email=t@t", "-c", "user.name=t",
        "commit", "-m", "roadmap")
    (pdir / "plans" / "roadmap.md").write_text("v2\n")
    broker = make_agent_broker(tmp_path, homes)
    plan = tmp_path / "p.md"
    plan.write_text("# p")
    with pytest.raises(DirtyCheckoutError) as ei:
        run(
            broker.create_session(
                cwd=str(pdir), agent="devin", prompt="go",
                plan_path=str(plan),
            )
        )
    assert ei.value.details["files"] == 1
    run(broker.shutdown())
