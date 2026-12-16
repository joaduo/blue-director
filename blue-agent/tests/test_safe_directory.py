"""git safe.directory registration: agent-user checkouts are
orchestrator-owned, so the broker registers them in the AGENT's
~/.gitconfig through the sudoers-pinned libexec helper.

`sudo` is faked on PATH (drops `-n -u <user>`, logs the argv) and the
helper is a stub — no real sudo, no real gitconfig touched."""
import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blue_agent import agent_users
from blue_agent.agent_users import register_safe_directories
from blue_agent.journal import journal_path, read_events

from test_agent_users import (  # noqa: F401
    fake_homes, make_agent_broker, project_dir, run,
)


def _exe(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def fake_sudo(tmp_path, monkeypatch):
    """PATH-injected sudo + stub helper. Returns (log, set_rc)."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    log = tmp_path / "sudo.log"
    rc_file = tmp_path / "helper.rc"
    rc_file.write_text("0")
    _exe(bindir / "sudo", f'echo "$*" >> "{log}"\nshift 3\nexec "$@"')
    helper = _exe(
        tmp_path / "git-safe-directory",
        f'echo "added $*"; echo "boom" >&2; exit $(cat "{rc_file}")',
    )
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.setattr(agent_users, "SAFE_DIR_HELPER", str(helper))
    monkeypatch.setenv("BLUE_AGENT_GIT_SAFE_DIRECTORY", "paths")

    def calls() -> list[str]:
        return log.read_text().splitlines() if log.exists() else []

    return calls, lambda rc: rc_file.write_text(str(rc)), helper


def test_off_mode_skips(tmp_path, monkeypatch):
    monkeypatch.setenv("BLUE_AGENT_GIT_SAFE_DIRECTORY", "off")
    res = run(register_safe_directories("work", [str(tmp_path)]))
    assert res["status"] == "skipped"


def test_self_user_skips(tmp_path, fake_sudo):
    calls, _, _ = fake_sudo
    me = agent_users._current_user()
    res = run(register_safe_directories(me, [str(tmp_path)]))
    assert res == {**res, "status": "skipped", "reason": "self-user"}
    assert calls() == []


def test_registers_realpaths_as_agent(tmp_path, fake_sudo):
    calls, _, helper = fake_sudo
    real = tmp_path / "proj"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    res = run(register_safe_directories(
        "work", [str(link), str(real), str(tmp_path / "missing")]
    ))
    assert res["status"] == "registered"
    assert res["paths"] == [os.path.realpath(real)]
    assert calls() == [
        f"-n -u work {helper} add {os.path.realpath(real)}"
    ]


def test_all_mode_registers_wildcard(tmp_path, fake_sudo, monkeypatch):
    calls, _, helper = fake_sudo
    monkeypatch.setenv("BLUE_AGENT_GIT_SAFE_DIRECTORY", "all")
    res = run(register_safe_directories("work", [str(tmp_path)]))
    assert res["status"] == "registered" and res["paths"] == ["*"]
    assert calls() == [f"-n -u work {helper} add *"]


def test_helper_failure_is_reported_not_raised(tmp_path, fake_sudo):
    _, set_rc, _ = fake_sudo
    set_rc(1)
    res = run(register_safe_directories("work", [str(tmp_path)]))
    assert res["status"] == "failed"
    assert "boom" in res["reason"]


def test_missing_helper_fails_with_hint(tmp_path, fake_sudo, monkeypatch):
    monkeypatch.setattr(agent_users, "SAFE_DIR_HELPER", str(tmp_path / "nope"))
    res = run(register_safe_directories("work", [str(tmp_path)]))
    assert res["status"] == "failed"
    assert "bsec user doctor work --fix" in res["reason"]


def test_dispatch_registers_checkout_once(tmp_path, fake_homes, fake_sudo):
    calls, _, helper = fake_sudo
    cwd = project_dir(fake_homes)
    os.makedirs(cwd)
    broker = make_agent_broker(tmp_path, fake_homes)
    b1 = run(broker.create_session(cwd=cwd, agent="devin", prompt="hi"))
    run(broker.create_session(cwd=cwd, agent="devin", prompt="again"))
    run(broker.shutdown())
    # Deduped: one helper call across both dispatches.
    assert calls() == [f"-n -u work {helper} add {os.path.realpath(cwd)}"]
    events = read_events(journal_path(cwd, "devin", b1))
    lc = [e["data"] for e in events if e["kind"] == "lifecycle"]
    safe = [e for e in lc if e["step"] == "git_safe_directory"]
    assert len(safe) == 1 and safe[0]["status"] == "registered"


def test_dispatch_failure_becomes_setup_warning(
    tmp_path, fake_homes, fake_sudo
):
    calls, set_rc, _ = fake_sudo
    set_rc(1)
    cwd = project_dir(fake_homes)
    os.makedirs(cwd)
    broker = make_agent_broker(tmp_path, fake_homes)
    b1 = run(broker.create_session(cwd=cwd, agent="devin", prompt="hi"))
    header = json.loads(
        journal_path(cwd, "devin", b1).read_text().splitlines()[0]
    )
    assert any("safe.directory" in w for w in header.get("warnings") or [])
    # Not deduped on failure — the next dispatch retries.
    set_rc(0)
    run(broker.create_session(cwd=cwd, agent="devin", prompt="again"))
    run(broker.shutdown())
    assert len(calls()) == 2


def test_provision_project_reports_registration(
    tmp_path, fake_homes, fake_sudo
):
    calls, _, _ = fake_sudo
    cwd = project_dir(fake_homes)
    os.makedirs(cwd)
    broker = make_agent_broker(tmp_path, fake_homes)
    out = run(broker.provision_project("work/alpha"))
    assert out["git_safe_directory"]["status"] == "registered"
    assert all(r["step"] != "git_safe_directory" for r in out["results"])
    # Explicit admin op re-asserts even after a dispatch registered it.
    run(broker.provision_project("work/alpha"))
    assert len(calls()) == 2
    run(broker.shutdown())
