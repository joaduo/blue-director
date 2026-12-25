"""Tests for agent-user isolation: cwd->(user, project) routing,
containment guardrail, per-user devin connection pool, and the
lifecycle script contract (env vars, ordering, journal events)."""
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blue_agent.agent_users import AgentUsersConfig, resolve_script_path
from blue_agent.broker import BlueBroker, BlueError
from blue_agent.journal import SessionIndex, journal_path, read_events

from test_broker import FakeSession, make_broker  # noqa: F401  (reuse)


@pytest.fixture
def fake_homes(monkeypatch, tmp_path):
    """Point agent_home at tmp dirs for fake users."""
    homes = {
        "work": str(tmp_path / "work"),
        "worker": str(tmp_path / "worker"),
        "myuser": str(tmp_path / "myuser"),
        "secretary-beta": str(tmp_path / "secretary-beta"),
    }
    monkeypatch.setattr("blue_agent.broker.agent_home", lambda u: homes.get(u))
    monkeypatch.setattr(
        "blue_agent.agent_users.agent_home", lambda u: homes.get(u)
    )
    return homes


def agent_users_cfg(tmp_path):
    return {
        "work": {
            "path": "~/projects",
            "projects": {
                "alpha": {"repo": "/src/alpha"},
                "beta": {"repo": "/src/alpha"},   # shared source -> worktree
                "gamma": {"repo": "/src/gamma"},
            },
        },
        "myuser": {
            "path": "~/src/libs",
            "projects": {"lib": {"repo": "./lib"}},
        },
    }


def project_dir(homes, user="work", name="alpha"):
    return os.path.join(homes[user], "projects", name)


def make_agent_broker(tmp_path, homes, *, scripts=None, users=None, **kw):
    index = SessionIndex(tmp_path / "state" / "index.json")
    factories = {
        "devin": lambda blue_id, store, **fkw: FakeSession(
            blue_id, store, adapter=fkw.get("event_adapter")
        )
    }
    return BlueBroker(
        index=index,
        session_factories=factories,
        agent_users=users or agent_users_cfg(tmp_path),
        agent_user_scripts=scripts or {},
        devin_path="/opt/devin/bin/devin",
        **kw,
    )


_LOOP = asyncio.new_event_loop()


def run(coro):
    return _LOOP.run_until_complete(coro)


def test_config_parsing():
    cfg = AgentUsersConfig.from_mapping(
        {"work": {"path": "~/projects", "projects": {"p": {"repo": "/r"}}}},
        {"setup_user": "scripts/setup_user.sh"},
        devin_path="/x/devin",
    )
    assert cfg is not None
    user = cfg.users["work"]
    assert user.path == "~/projects"
    assert user.projects["p"].repo == "/r"
    assert cfg.scripts.setup_user == "scripts/setup_user.sh"
    assert cfg.scripts.teardown_plan is None
    assert cfg.devin_path == "/x/devin"
    # Empty config -> legacy mode.
    assert AgentUsersConfig.from_mapping(None) is None
    assert AgentUsersConfig.from_mapping({}) is None


def test_script_path_resolution(tmp_path, monkeypatch):
    assert resolve_script_path("/abs/x.sh") == __import__("pathlib").Path("/abs/x.sh")
    home = tmp_path / "home"
    monkeypatch.setattr(
        "blue_agent.agent_users.Path.home", lambda: home
    ) if False else None
    # ~ expansion uses real home — just assert it produces an absolute path.
    assert resolve_script_path("~/x.sh").is_absolute()
    # Bare -> repo-relative.
    bare = resolve_script_path("scripts/setup_user.sh")
    assert bare.is_absolute() and "blue-agent" in str(bare)


def test_default_opencode_path_same_user(monkeypatch, tmp_path):
    """Same-user spawns (agent_user=None) resolve the CALLER's own
    ~/.opencode/bin install — it never lands on PATH, so the fallback
    alone can't reach it."""
    import blue_agent.agent_users as au

    monkeypatch.setattr(au.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        au, "OPENCODE_LIBEXEC_BIN", str(tmp_path / "libexec-opencode")
    )
    assert au.default_opencode_path(None) == "opencode"
    exe = tmp_path / ".opencode" / "bin" / "opencode"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    assert au.default_opencode_path(None) == str(exe)
    # ~/.local/bin works too when ~/.opencode is absent.
    exe.unlink()
    exe.parent.rmdir()
    exe2 = tmp_path / ".local" / "bin" / "opencode"
    exe2.parent.mkdir(parents=True)
    exe2.write_text("#!/bin/sh\n")
    assert au.default_opencode_path(None) == str(exe2)


def test_default_opencode_path_agent_user(monkeypatch, tmp_path, fake_homes):
    """Dedicated agent users resolve THEIR home, not the caller's."""
    import blue_agent.agent_users as au

    monkeypatch.setattr(au.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        au, "OPENCODE_LIBEXEC_BIN", str(tmp_path / "libexec-opencode")
    )
    exe = tmp_path / "worker" / ".opencode" / "bin" / "opencode"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    assert au.default_opencode_path("worker") == str(exe)
    # Unknown user -> no home -> PATH fallback.
    assert au.default_opencode_path("nobody-here") == "opencode"


def test_routing_and_header(tmp_path, fake_homes):
    broker = make_agent_broker(tmp_path, fake_homes)
    cwd = project_dir(fake_homes)
    blue_id = run(broker.create_session(cwd=cwd, agent="devin", prompt="hi"))
    header = json.loads(
        journal_path(cwd, "devin", blue_id).read_text().splitlines()[0]
    )
    assert header["agent_user"] == "work"
    st = run(broker.status(blue_id))
    assert st["agent_user"] == "work"
    run(broker.shutdown())


def test_containment_guardrail(tmp_path, fake_homes):
    broker = make_agent_broker(tmp_path, fake_homes)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    with pytest.raises(BlueError, match="not inside any configured"):
        run(broker.create_session(cwd=str(outside), agent="devin", prompt="hi"))
    run(broker.shutdown())


def test_nested_cwd_resolves_project(tmp_path, fake_homes):
    broker = make_agent_broker(tmp_path, fake_homes)
    nested = os.path.join(project_dir(fake_homes), "sub", "dir")
    os.makedirs(nested)
    blue_id = run(broker.create_session(cwd=nested, agent="devin", prompt="hi"))
    header = json.loads(
        journal_path(nested, "devin", blue_id).read_text().splitlines()[0]
    )
    assert header["agent_user"] == "work"
    run(broker.shutdown())


def test_devin_conn_pool_per_user(tmp_path, fake_homes):
    broker = make_agent_broker(tmp_path, fake_homes)
    w1 = broker._devin_connection("work")
    w2 = broker._devin_connection("work")
    p1 = broker._devin_connection("worker")
    assert w1 is w2
    assert w1 is not p1
    assert w1.run_as == "work"
    assert p1.run_as == "worker"
    assert w1.bin_path == "/opt/devin/bin/devin"
    # Legacy key pools separately.
    legacy = broker._devin_connection(None)
    assert legacy.run_as is None
    assert legacy is not w1
    run(broker.shutdown())


def test_devin_conn_pool_per_conversation(tmp_path, fake_homes):
    """A conversation-bound session needs its own acp proc — the
    conn's child env is fixed at spawn, so BLUE_CONVERSATION_ID can
    only differ across conns."""
    broker = make_agent_broker(tmp_path, fake_homes)
    plain = broker._devin_connection("work")
    bound = broker._devin_connection("work", "2026-01-01#003")
    assert bound is not plain
    assert bound is broker._devin_connection("work", "2026-01-01#003")
    assert bound.run_as == "work"
    assert bound.child_env()["BLUE_CONVERSATION_ID"] == "2026-01-01#003"
    assert "BLUE_CONVERSATION_ID" not in plain.child_env()
    run(broker.shutdown())


def _script(path, body):
    path.write_text("#!/bin/bash\n" + body + "\n")
    return str(path)


def test_lifecycle_scripts_env_and_events(tmp_path, fake_homes, monkeypatch):
    capture = tmp_path / "capture.log"
    monkeypatch.setenv("CAPTURE_FILE", str(capture))
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    rec = 'echo "$0|$AGENT_USER|$PROJECT_NAME|$PROJECT_PATH|$REPO_SOURCE|$EXTRA|$BRANCH|$PLAN_NAME|$BLUE_ID" >> "$CAPTURE_FILE"'
    scripts = {
        "setup_user": _script(scripts_dir / "su.sh", rec),
        "setup_project": _script(scripts_dir / "sp.sh", rec + '\nmkdir -p "$PROJECT_PATH"'),
        "setup_plan": _script(scripts_dir / "spl.sh", rec),
        "teardown_plan": _script(scripts_dir / "td.sh", rec),
    }
    broker = make_agent_broker(tmp_path, fake_homes, scripts=scripts)
    cwd = project_dir(fake_homes)
    plan = tmp_path / "my-cool-plan.md"
    plan.write_text("# plan")
    blue_id = run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="do it", plan_path=str(plan)
        )
    )
    run(broker.shutdown())  # gathers the teardown task

    lines = capture.read_text().splitlines()
    # Order: setup_user, setup_project, setup_plan, teardown_plan.
    assert [l.split("|")[0].split("/")[-1] for l in lines] == [
        "su.sh", "sp.sh", "spl.sh", "td.sh",
    ]
    setup_project = lines[1].split("|")
    assert setup_project[1] == "work"
    assert setup_project[2] == "alpha"
    assert setup_project[3] == cwd
    assert setup_project[4] == "/src/alpha"
    # setup_plan got plan env.
    plan_line = lines[2].split("|")
    assert plan_line[6] == "my-cool-plan"      # BRANCH = slug(stem)
    assert plan_line[7] == "my-cool-plan.md"   # PLAN_NAME
    # teardown got BLUE_ID.
    assert lines[3].split("|")[8] == blue_id

    # Journal carries lifecycle events for setup + teardown.
    events = read_events(journal_path(cwd, "devin", blue_id))
    lc_events = [e for e in events if e["kind"] == "lifecycle"]
    phases = [e["data"]["phase"] for e in lc_events]
    assert phases.count("setup") == 3
    assert phases.count("teardown") == 1
    steps = {e["data"]["step"] for e in lc_events}
    assert steps == {"setup_user", "setup_project", "setup_plan", "teardown_plan"}


def test_branch_env_contract(tmp_path, fake_homes, monkeypatch):
    """Dispatch branch params reach setup_plan via the env contract —
    defaults emitted when absent."""
    capture = tmp_path / "capture.log"
    monkeypatch.setenv("CAPTURE_FILE", str(capture))
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    rec = 'echo "$BRANCH_MODE|$BRANCH_BASE|$BRANCH_NAME|$BRANCH_FETCH|$BRANCH" >> "$CAPTURE_FILE"'
    scripts = {
        "setup_plan": _script(scripts_dir / "spl.sh", rec),
    }
    broker = make_agent_broker(tmp_path, fake_homes, scripts=scripts)
    cwd = project_dir(fake_homes)
    plan = tmp_path / "my-plan.md"
    plan.write_text("# p")
    run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="go", plan_path=str(plan),
            branch_mode="from", branch_base="develop",
            branch_name="feat-x", branch_fetch="false",
        )
    )
    plan2 = tmp_path / "other.md"
    plan2.write_text("# p")
    run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="go", plan_path=str(plan2)
        )
    )
    run(broker.shutdown())
    assert capture.read_text().splitlines() == [
        "from|develop|feat-x|0|my-plan",
        "new|||1|other",
    ]


def test_setup_project_runs_once_per_project(tmp_path, fake_homes, monkeypatch):
    capture = tmp_path / "capture.log"
    monkeypatch.setenv("CAPTURE_FILE", str(capture))
    s = tmp_path / "sp.sh"
    s.write_text('#!/bin/bash\necho "setup_project" >> "$CAPTURE_FILE"\nmkdir -p "$PROJECT_PATH"')
    broker = make_agent_broker(
        tmp_path, fake_homes, scripts={"setup_project": str(s)}
    )
    cwd = project_dir(fake_homes)
    run(broker.create_session(cwd=cwd, agent="devin", prompt="one"))
    run(broker.create_session(cwd=cwd, agent="devin", prompt="two"))
    # Second project under same user still triggers (different key).
    cwd2 = project_dir(fake_homes, name="gamma")
    run(broker.create_session(cwd=cwd2, agent="devin", prompt="three"))
    run(broker.shutdown())
    assert capture.read_text().splitlines() == [
        "setup_project", "setup_project",
    ]


def test_shared_source_env(tmp_path, fake_homes, monkeypatch):
    capture = tmp_path / "capture.log"
    monkeypatch.setenv("CAPTURE_FILE", str(capture))
    s = tmp_path / "sp.sh"
    s.write_text(
        '#!/bin/bash\necho "shared=$SHARED_SOURCE_PROJECT path=$SHARED_SOURCE_PATH" >> "$CAPTURE_FILE"\nmkdir -p "$PROJECT_PATH"'
    )
    broker = make_agent_broker(
        tmp_path, fake_homes, scripts={"setup_project": str(s)}
    )
    # beta shares repo with alpha -> SHARED_SOURCE_* points at alpha.
    cwd = project_dir(fake_homes, name="beta")
    run(broker.create_session(cwd=cwd, agent="devin", prompt="hi"))
    run(broker.shutdown())
    line = capture.read_text().strip()
    assert "shared=alpha" in line
    assert f"path={project_dir(fake_homes, name='alpha')}" in line


def test_setup_failure_aborts_session(tmp_path, fake_homes):
    s = tmp_path / "bad.sh"
    s.write_text("#!/bin/bash\nexit 3\n")
    broker = make_agent_broker(
        tmp_path, fake_homes, scripts={"setup_project": str(s)}
    )
    cwd = project_dir(fake_homes)
    with pytest.raises(Exception, match="setup_project failed"):
        run(broker.create_session(cwd=cwd, agent="devin", prompt="hi"))
    run(broker.shutdown())


def test_update_config_swaps_routing(tmp_path, fake_homes):
    """PUT /config semantics: legacy -> configured -> legacy, plus
    no-op detection on identical payloads."""
    index = SessionIndex(tmp_path / "state" / "index.json")
    broker = BlueBroker(
        index=index,
        session_factories={
            "devin": lambda blue_id, store, **fkw: FakeSession(
                blue_id, store, adapter=fkw.get("event_adapter")
            )
        },
        devin_path="/opt/devin/bin/devin",
    )
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    # Legacy mode: any cwd accepted.
    run(broker.create_session(cwd=str(outside), agent="devin", prompt="hi"))
    # Push config -> containment guardrail activates.
    res = run(
        broker.update_config(
            agent_users=agent_users_cfg(tmp_path),
            agent_user_scripts={},
        )
    )
    assert res["changed"] is True
    assert res["agent_users"]["work"]["projects"] == ["alpha", "beta", "gamma"]
    with pytest.raises(BlueError, match="not inside any configured"):
        run(broker.create_session(cwd=str(outside), agent="devin", prompt="hi"))
    # Identical payload -> no-op.
    res2 = run(
        broker.update_config(
            agent_users=agent_users_cfg(tmp_path),
            agent_user_scripts={},
        )
    )
    assert res2["changed"] is False
    # Clearing -> legacy mode again.
    res3 = run(broker.update_config())
    assert res3["changed"] is True
    assert res3["agent_users"] == {}
    run(broker.create_session(cwd=str(outside), agent="devin", prompt="hi"))
    run(broker.shutdown())


def test_identical_config_push_preserves_dedupe(
    tmp_path, fake_homes, monkeypatch
):
    """Re-pushing the same config must NOT re-run setup_user — the
    per-process dedupe sets only reset on actual changes."""
    capture = tmp_path / "capture.log"
    monkeypatch.setenv("CAPTURE_FILE", str(capture))
    s = tmp_path / "su.sh"
    s.write_text('#!/bin/bash\necho "setup_user" >> "$CAPTURE_FILE"')
    scripts = {"setup_user": str(s)}
    users = agent_users_cfg(tmp_path)
    broker = make_agent_broker(tmp_path, fake_homes, scripts=scripts)
    run(
        broker.create_session(
            cwd=project_dir(fake_homes), agent="devin", prompt="one"
        )
    )
    run(
        broker.update_config(
            agent_users=users,
            agent_user_scripts=scripts,
            devin_path="/opt/devin/bin/devin",
        )
    )
    run(
        broker.create_session(
            cwd=project_dir(fake_homes, name="gamma"),
            agent="devin",
            prompt="two",
        )
    )
    run(broker.shutdown())
    assert capture.read_text().splitlines() == ["setup_user"]


def test_config_summary_warns_on_missing_script(tmp_path, fake_homes):
    broker = make_agent_broker(tmp_path, fake_homes)
    snap = broker.config_snapshot()
    assert snap["agent_users"]["work"]["projects"] == [
        "alpha", "beta", "gamma",
    ]
    res = run(
        broker.update_config(
            agent_users=agent_users_cfg(tmp_path),
            agent_user_scripts={"setup_user": "scripts/does_not_exist.sh"},
        )
    )
    assert any("does_not_exist" in w for w in res["warnings"])
    run(broker.shutdown())


def test_reattach_uses_same_agent_user(tmp_path, fake_homes):
    """A second broker on the same index resolves agent_user from cwd
    again — conn factory receives the same run_as."""
    broker = make_agent_broker(tmp_path, fake_homes)
    cwd = project_dir(fake_homes)
    blue_id = run(broker.create_session(cwd=cwd, agent="devin", prompt="hi"))
    run(broker.shutdown())

    seen = []

    def factory(blue_id_, store, **kw):
        sess = FakeSession(blue_id_, store, adapter=kw.get("event_adapter"))
        seen.append(sess)
        return sess

    index = SessionIndex(tmp_path / "state" / "index.json")
    broker2 = BlueBroker(
        index=index,
        session_factories={"devin": factory},
        agent_users=agent_users_cfg(tmp_path),
        devin_path="/opt/devin/bin/devin",
    )
    run(broker2.send(blue_id, "follow up"))
    header = json.loads(
        journal_path(cwd, "devin", blue_id).read_text().splitlines()[0]
    )
    assert header["agent_user"] == "work"
    run(broker2.shutdown())


# -- schema extensions: branch / kind / per-entry setup_scripts -----------------


def secretary_users_cfg(homes):
    """One secretary user whose home project is kind: secretary-home."""
    return {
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


def test_config_parsing_branch_kind_scripts():
    cfg = AgentUsersConfig.from_mapping(
        {
            "u": {
                "path": "~/projects",
                "setup_scripts": {"setup_user": "user_su.sh"},
                "projects": {
                    "p": {
                        "repo": "/r",
                        "branch": "beta",
                        "kind": "secretary-home",
                        "setup_scripts": {"setup_project": "proj_sp.sh"},
                    }
                },
            }
        },
        {"setup_user": "cfg_su.sh", "setup_project": "cfg_sp.sh"},
    )
    user = cfg.users["u"]
    proj = user.projects["p"]
    assert proj.branch == "beta"
    assert proj.kind == "secretary-home"
    assert proj.setup_scripts.get("setup_project") == "proj_sp.sh"
    assert user.setup_scripts.get("setup_user") == "user_su.sh"
    assert cfg.scripts.get("setup_project") == "cfg_sp.sh"


def test_setup_scripts_override_resolution(tmp_path, fake_homes, monkeypatch):
    """Per-key project > user > config: the project script runs for
    setup_project, the user's for setup_user, config's for the rest."""
    capture = tmp_path / "capture.log"
    monkeypatch.setenv("CAPTURE_FILE", str(capture))
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()

    def rec(tag):
        return _script(
            scripts_dir / f"{tag}.sh",
            f'echo "{tag}" >> "$CAPTURE_FILE"\nmkdir -p "$PROJECT_PATH"',
        )

    users = {
        "work": {
            "path": "~/projects",
            "setup_scripts": {"setup_user": rec("user-su")},
            "projects": {
                "alpha": {
                    "repo": "/src/alpha",
                    "setup_scripts": {"setup_project": rec("proj-sp")},
                }
            },
        }
    }
    scripts = {
        "setup_user": rec("cfg-su"),
        "setup_project": rec("cfg-sp"),
        "setup_plan": rec("cfg-spl"),
    }
    broker = make_agent_broker(
        tmp_path, fake_homes, users=users, scripts=scripts
    )
    cwd = project_dir(fake_homes)
    plan = tmp_path / "p.md"
    plan.write_text("# p")
    run(
        broker.create_session(
            cwd=cwd, agent="devin", prompt="go", plan_path=str(plan)
        )
    )
    run(broker.shutdown())
    assert capture.read_text().splitlines() == [
        "user-su", "proj-sp", "cfg-spl",
    ]


def test_project_branch_feeds_branch_env(tmp_path, fake_homes, monkeypatch):
    """No plan slug -> setup_project's BRANCH is the declared project
    branch (the home env's checkout target)."""
    capture = tmp_path / "capture.log"
    monkeypatch.setenv("CAPTURE_FILE", str(capture))
    s = tmp_path / "sp.sh"
    s.write_text(
        '#!/bin/bash\necho "BRANCH=$BRANCH" >> "$CAPTURE_FILE"\n'
        'mkdir -p "$PROJECT_PATH"'
    )
    broker = make_agent_broker(
        tmp_path,
        fake_homes,
        users=secretary_users_cfg(fake_homes),
        scripts={"setup_project": str(s)},
    )
    cwd = project_dir(fake_homes, user="secretary-beta", name="beta")
    run(broker.create_session(cwd=cwd, agent="devin", prompt="hi"))
    run(broker.shutdown())
    assert capture.read_text().splitlines() == ["BRANCH=beta"]
