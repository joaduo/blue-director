"""API tests — httpx ASGI transport against create_app() with fake
backend sessions. Covers the REST surface incl. SSE streaming."""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from httpx import ASGITransport, AsyncClient

from blue_agent.api import create_app
from blue_agent.broker import BlueBroker
from blue_agent.journal import SessionIndex

from test_broker import FakeSession


@pytest.fixture()
def env(tmp_path):
    FakeSession.instances = []
    index = SessionIndex(tmp_path / "state" / "index.json")
    factories = {
        "devin": lambda blue_id, store, **kw: FakeSession(
            blue_id, store, auto_finish=True, adapter=kw.get("event_adapter")
        ),
        "claude": lambda blue_id, store, **kw: FakeSession(
            blue_id, store, auto_finish=True, adapter=kw.get("event_adapter")
        ),
    }
    broker = BlueBroker(index=index, session_factories=factories)
    app = create_app(broker)
    return broker, app, tmp_path


_LOOP = asyncio.new_event_loop()


def run(coro):
    return _LOOP.run_until_complete(coro)


def make_client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def test_create_and_status_flow(env):
    broker, app, tmp_path = env

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/sessions",
                json={
                    "cwd": str(tmp_path),
                    "agent": "devin",
                    "prompt": "do it",
                    "name": "api-test",
                },
            )
            assert r.status_code == 201, r.text
            blue_id = r.json()["blue_id"]
            assert blue_id.startswith("devin-api-test-")

            r = await client.get(f"/sessions/{blue_id}")
            assert r.status_code == 200
            st = r.json()
            assert st["state"] == "idle"
            assert st["agent"] == "devin"

            r = await client.get("/sessions", params={"cwd": str(tmp_path)})
            assert r.status_code == 200
            assert len(r.json()["sessions"]) == 1

            r = await client.get(f"/sessions/{blue_id}/events")
            kinds = [e["kind"] for e in r.json()["events"]]
            assert kinds == ["user_message", "turn_result"]

            r = await client.get(f"/sessions/{blue_id}/raw")
            assert r.status_code == 200
            assert "user_message" in r.text

            r = await client.delete(f"/sessions/{blue_id}")
            assert r.json()["ok"] is True

    run(go())
    run(broker.shutdown())


def test_send_and_permission_routes(env):
    broker, app, tmp_path = env

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/sessions",
                json={"cwd": str(tmp_path), "agent": "claude", "prompt": "hi"},
            )
            blue_id = r.json()["blue_id"]

            r = await client.post(
                f"/sessions/{blue_id}/messages", json={"text": "more"}
            )
            assert r.status_code == 202
            assert r.json()["accepted"] is True

            r = await client.post(
                f"/sessions/{blue_id}/permissions/perm-1",
                json={"decision": "allow"},
            )
            assert r.json()["ok"] is True

            r = await client.post(f"/sessions/{blue_id}/interrupt")
            assert r.json()["ok"] is True

    run(go())
    run(broker.shutdown())


def test_events_window_and_history_routes(env):
    broker, app, tmp_path = env

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/sessions",
                json={
                    "cwd": str(tmp_path),
                    "agent": "devin",
                    "prompt": "hi",
                    "name": "hist",
                },
            )
            blue_id = r.json()["blue_id"]

            # /events window params.
            r = await client.get(
                f"/sessions/{blue_id}/events", params={"limit": 1}
            )
            assert [e["kind"] for e in r.json()["events"]] == [
                "turn_result"
            ]
            r = await client.get(
                f"/sessions/{blue_id}/events",
                params={"kinds": "user_message"},
            )
            assert len(r.json()["events"]) == 1

            # /history turns + messages views.
            r = await client.get(
                f"/sessions/{blue_id}/history", params={"view": "turns"}
            )
            assert r.status_code == 200
            body = r.json()
            assert body["view"] == "turns"
            assert body["total"] == 1
            assert body["items"][0]["prompt"] == "hi"
            assert body["items"][0]["outcome"] == "finished"

            r = await client.get(
                f"/sessions/{blue_id}/history",
                params={"view": "messages", "kinds": "all"},
            )
            assert r.json()["total"] == 2

            r = await client.get(
                "/sessions/devin-nope-000000/history"
            )
            assert r.status_code == 400
            r = await client.get(
                f"/sessions/{blue_id}/history", params={"view": "bogus"}
            )
            assert r.status_code == 400

    run(go())
    run(broker.shutdown())


def test_steps_and_fork_routes(env):
    broker, app, tmp_path = env

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/sessions",
                json={"cwd": str(tmp_path), "agent": "devin", "prompt": "hi"},
            )
            blue_id = r.json()["blue_id"]
            sess = FakeSession.instances[0]
            sess.step_list = [
                {"step_id": "s-1", "fork_target_node_id": 27}
            ]

            r = await client.get(f"/sessions/{blue_id}/steps")
            assert r.status_code == 200
            assert r.json()["steps"] == sess.step_list

            r = await client.post(
                f"/sessions/{blue_id}/fork",
                json={"target_node_id": 27},
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["forked_session_id"] == "cli-forked-1"
            assert body["forked_from"] == blue_id
            new_id = body["blue_id"]
            assert new_id != blue_id

            # The fork's status resolves its own journal + native id.
            r = await client.get(f"/sessions/{new_id}")
            assert r.status_code == 200
            assert r.json()["native_id"] == "cli-forked-1"

            r = await client.get("/sessions/devin-nope-000000/steps")
            assert r.status_code == 400
            r = await client.post(
                "/sessions/devin-nope-000000/fork",
                json={"target_node_id": 1},
            )
            assert r.status_code == 400

    run(go())
    run(broker.shutdown())


def test_fork_accepts_claude_message_uuid(env):
    broker, app, tmp_path = env

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/sessions",
                json={"cwd": str(tmp_path), "agent": "claude", "prompt": "hi"},
            )
            blue_id = r.json()["blue_id"]
            sess = FakeSession.instances[0]

            # A message-uuid anchor passes through un-coerced.
            r = await client.post(
                f"/sessions/{blue_id}/fork",
                json={"target_node_id": "u-1"},
            )
            assert r.status_code == 200, r.text
            assert sess.fork_calls == ["u-1"]

            # A null anchor forks the full transcript.
            r = await client.post(
                f"/sessions/{blue_id}/fork",
                json={"target_node_id": None},
            )
            assert r.status_code == 200, r.text
            assert sess.fork_calls[-1] is None

    run(go())
    run(broker.shutdown())


def test_fork_busy_409(env):
    broker, app, tmp_path = env

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/sessions",
                json={"cwd": str(tmp_path), "agent": "devin", "prompt": "hi"},
            )
            blue_id = r.json()["blue_id"]
            FakeSession.instances[0].status = "running"
            r = await client.post(
                f"/sessions/{blue_id}/fork",
                json={"target_node_id": 27},
            )
            assert r.status_code == 409
            assert r.json()["detail"]["code"] == "session_busy"

    run(go())
    run(broker.shutdown())


def test_unknown_session_400(env):
    broker, app, tmp_path = env

    async def go():
        async with make_client(app) as client:
            r = await client.get("/sessions/devin-nope-000000")
            assert r.status_code == 400
            r = await client.get("/sessions/devin-nope-000000/events")
            assert r.status_code == 400

    run(go())
    run(broker.shutdown())


def test_dirty_checkout_409_and_dispatch_fields(tmp_path, monkeypatch):
    """Structured 409 for the clean-checkout gate + the five dispatch
    fields flow through SessionCreate -> broker."""
    from pathlib import Path

    from test_agent_users import make_agent_broker, project_dir
    from test_checkout_gate import git, make_dirty, seed_repo

    homes = {
        "work": str(tmp_path / "work"),
        "worker": str(tmp_path / "worker"),
        "myuser": str(tmp_path / "myuser"),
    }
    monkeypatch.setattr(
        "blue_agent.broker.agent_home", lambda u: homes.get(u)
    )
    monkeypatch.setattr(
        "blue_agent.agent_users.agent_home", lambda u: homes.get(u)
    )
    pdir = seed_repo(Path(project_dir(homes)))
    make_dirty(pdir)
    broker = make_agent_broker(tmp_path, homes)
    app = create_app(broker)
    plan = tmp_path / "p.md"
    plan.write_text("# p")

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/sessions",
                json={
                    "cwd": str(pdir), "agent": "devin", "prompt": "go",
                    "plan_path": str(plan), "branch_mode": "from",
                    "branch_base": "main", "branch_fetch": "false",
                },
            )
            assert r.status_code == 409
            detail = r.json()["detail"]
            assert detail["code"] == "dirty_checkout"
            assert detail["project"] == "alpha"
            assert detail["options"] == ["wipe", "preserve"]
            assert detail["files"] == 2

            # With the remedy the same call succeeds.
            r = await client.post(
                "/sessions",
                json={
                    "cwd": str(pdir), "agent": "devin", "prompt": "go",
                    "plan_path": str(plan), "pre_setup": "wipe",
                },
            )
            assert r.status_code == 201
            st = await client.get(f"/sessions/{r.json()['blue_id']}")
            assert st.status_code == 200
            assert st.json()["warnings"] == []

    run(go())
    run(broker.shutdown())


def test_lifecycle_error_structured_500(tmp_path, monkeypatch):
    """A failing lifecycle script answers a structured detail dict —
    code/step/script/rc/tails — instead of a bare 500."""
    from test_agent_users import make_agent_broker, project_dir

    homes = {
        "work": str(tmp_path / "work"),
        "worker": str(tmp_path / "worker"),
        "myuser": str(tmp_path / "myuser"),
    }
    monkeypatch.setattr(
        "blue_agent.broker.agent_home", lambda u: homes.get(u)
    )
    monkeypatch.setattr(
        "blue_agent.agent_users.agent_home", lambda u: homes.get(u)
    )
    fail = tmp_path / "fail_setup_plan.sh"
    fail.write_text('echo "push failed: no origin" >&2\nexit 3\n')
    broker = make_agent_broker(
        tmp_path, homes, scripts={"setup_plan": str(fail)}
    )
    app = create_app(broker)
    pdir = project_dir(homes)
    plan = tmp_path / "p.md"
    plan.write_text("# p")

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/sessions",
                json={
                    "cwd": pdir, "agent": "devin", "prompt": "go",
                    "plan_path": str(plan),
                },
            )
            assert r.status_code == 500
            detail = r.json()["detail"]
            assert detail["code"] == "lifecycle_failed"
            assert detail["step"] == "setup_plan"
            assert detail["script"] == str(fail)
            assert detail["rc"] == 3
            assert "push failed: no origin" in detail["stderr_tail"]
            assert "setup_plan failed rc=3" in detail["message"]

    run(go())
    run(broker.shutdown())


def test_unhandled_error_structured_500(env, monkeypatch):
    """Catch-all handler — unexpected exceptions still answer a
    structured detail dict (and the traceback hits the log)."""
    broker, app, tmp_path = env

    def boom(*a, **kw):
        raise ValueError("kaboom")

    monkeypatch.setattr(broker, "status", boom)

    async def go():
        # ServerErrorMiddleware re-raises after responding — silence it.
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            r = await client.get("/sessions/devin-x-000000")
            assert r.status_code == 500
            detail = r.json()["detail"]
            assert detail["code"] == "internal"
            assert detail["type"] == "ValueError"
            assert "kaboom" in detail["message"]

    run(go())
    run(broker.shutdown())


def test_sse_stream_delivers_live_frames(env):
    """Real uvicorn on an ephemeral port — ASGITransport buffers whole
    responses and cannot exercise SSE incrementally."""
    import uvicorn

    broker, app, tmp_path = env
    # Hold the turn open so the stream sees live frames.
    broker._factories["devin"] = lambda blue_id, store, **kw: FakeSession(
        blue_id, store, auto_finish=False, adapter=kw.get("event_adapter")
    )

    async def go():
        config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
        server = uvicorn.Server(config)
        task = asyncio.create_task(server.serve())
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.01)
        assert server.started
        port = server.servers[0].sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        try:
            async with AsyncClient(base_url=base) as client:
                r = await client.post(
                    "/sessions",
                    json={"cwd": str(tmp_path), "agent": "devin", "prompt": "hold"},
                )
                blue_id = r.json()["blue_id"]

                frames = []

                async def read_stream():
                    async with client.stream(
                        "GET", f"/sessions/{blue_id}/stream"
                    ) as resp:
                        assert resp.status_code == 200
                        assert "text/event-stream" in resp.headers["content-type"]
                        async for line in resp.aiter_lines():
                            if line.startswith("data: "):
                                frames.append(json.loads(line[6:]))
                                if any(f["kind"] == "turn_result" for f in frames):
                                    return
                            if len(frames) > 10:
                                return

                task_r = asyncio.create_task(read_stream())
                sess = FakeSession.instances[0]
                for _ in range(200):
                    if sess.subscribers:
                        break
                    await asyncio.sleep(0.01)
                assert sess.subscribers, "stream never subscribed"
                sess.finish()
                await asyncio.wait_for(task_r, timeout=5)

                kinds = [f["kind"] for f in frames]
                assert "turn_result" in kinds
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=5)

    run(go())
    run(broker.shutdown())


def _repo_env(tmp_path, monkeypatch):
    """broker wired with agent_users + a real local source/clone —
    shared by the repo-admin endpoint tests."""
    from pathlib import Path

    from test_agent_users import make_agent_broker, project_dir
    from test_repo_sync import clone, seed_repo, users_cfg

    homes = {
        "work": str(tmp_path / "work"),
        "myuser": str(tmp_path / "myuser"),
    }
    monkeypatch.setattr(
        "blue_agent.broker.agent_home", lambda u: homes.get(u)
    )
    monkeypatch.setattr(
        "blue_agent.agent_users.agent_home", lambda u: homes.get(u)
    )
    src = seed_repo(tmp_path / "src")
    agent = clone(src, Path(project_dir(homes)))
    broker = make_agent_broker(
        tmp_path, homes, users=users_cfg(src)
    )
    return broker, create_app(broker), src, agent


def test_repo_status_contract_and_validation(tmp_path, monkeypatch):
    """POST /repo/status returns the source+comparison contract;
    unknown projects answer the structured code, raw paths never
    resolve."""
    broker, app, src, agent = _repo_env(tmp_path, monkeypatch)

    async def go():
        async with make_client(app) as client:
            r = await client.post("/repo/status", json={"project": "alpha"})
            assert r.status_code == 200, r.text
            st = r.json()
            assert st["project"] == "alpha"
            assert st["agent_user"] == "work"
            assert st["source"]["local"] is True
            assert st["comparison"]["source_ref"] == "main"
            assert st["comparison"]["target_ref"] == "main"

            # `all` reports every checkout; bad refs are structured.
            r = await client.post(
                "/repo/status", json={"project": "alpha", "checkout": "all"}
            )
            assert r.status_code == 200
            assert len(r.json()["checkouts"]) == 1

            r = await client.post("/repo/status", json={"project": "nope"})
            assert r.status_code == 400
            assert r.json()["detail"]["code"] == "unknown_project"

            r = await client.post(
                "/repo/status", json={"project": str(src)}
            )
            assert r.status_code == 400
            assert r.json()["detail"]["code"] == "unknown_project"

            r = await client.post(
                "/repo/status",
                json={"project": "alpha", "checkout": "alpha-9"},
            )
            assert r.status_code == 400

    run(go())
    run(broker.shutdown())


def test_repo_sync_contract_and_errors(tmp_path, monkeypatch):
    """POST /repo/sync: happy path reports the resolved ref pair and
    before/after; validation + dirty + busy errors are structured."""
    from test_repo_sync import commit

    broker, app, src, agent = _repo_env(tmp_path, monkeypatch)
    commit(src, "two.txt", "source commit\n")

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/repo/sync",
                json={"project": "alpha", "direction": "source_to_agent"},
            )
            assert r.status_code == 200, r.text
            out = r.json()
            assert out["source"]["ref"] == "main"
            assert out["target"]["ref"] == "main"
            assert out["before"]["behind"] == 1
            assert out["after"]["behind"] == 0

            r = await client.post(
                "/repo/sync",
                json={"project": "alpha", "direction": "sideways"},
            )
            assert r.status_code == 400

            r = await client.post(
                "/repo/sync",
                json={"project": "nope", "direction": "source_to_agent"},
            )
            assert r.status_code == 400
            assert r.json()["detail"]["code"] == "unknown_project"

            # agent_to_source pushes refs — agent worktree dirt is
            # irrelevant. The source-side guards: pushing onto the
            # source's checked-out branch is a 409 unless
            # switch_to_target; with a dirty source worktree the
            # dirty contract fires.
            (agent / "file.txt").write_text("dirty\n")
            r = await client.post(
                "/repo/sync",
                json={"project": "alpha", "direction": "agent_to_source",
                      "target_ref": "main"},
            )
            assert r.status_code == 409
            assert r.json()["detail"]["code"] == "branch_checked_out"

            (src / "file.txt").write_text("source dirty\n")
            r = await client.post(
                "/repo/sync",
                json={"project": "alpha", "direction": "agent_to_source",
                      "target_ref": "main", "switch_to_target": True},
            )
            assert r.status_code == 409
            assert r.json()["detail"]["code"] == "dirty_checkout"

    run(go())
    run(broker.shutdown())


def test_repo_sync_dirty_409(tmp_path, monkeypatch):
    """dirty=fail on a dirty AGENT checkout answers the dirty_checkout
    contract with a pre_setup_branch offer."""
    broker, app, src, agent = _repo_env(tmp_path, monkeypatch)
    (agent / "file.txt").write_text("dirty\n")

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/repo/sync",
                json={"project": "alpha", "direction": "source_to_agent"},
            )
            assert r.status_code == 409
            detail = r.json()["detail"]
            assert detail["code"] == "dirty_checkout"
            assert detail["options"] == ["preserve"]
            assert detail["pre_setup_branch"].endswith("--pre-setup")

    run(go())
    run(broker.shutdown())


def test_repo_branch_and_provision_routes(tmp_path, monkeypatch):
    """POST /repo/branch list/create/checkout contract; provision
    runs lifecycle steps on demand."""
    broker, app, src, agent = _repo_env(tmp_path, monkeypatch)

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/repo/branch", json={"project": "alpha", "action": "list"}
            )
            assert r.status_code == 200, r.text
            assert r.json()["current"] == "main"
            assert "main" in [b["name"] for b in r.json()["branches"]]

            r = await client.post(
                "/repo/branch",
                json={"project": "alpha", "action": "create",
                      "branch": "api-branch"},
            )
            assert r.status_code == 200
            assert "api-branch" in [
                b["name"] for b in r.json()["branches"]
            ]

            r = await client.post(
                "/repo/branch",
                json={"project": "alpha", "action": "create",
                      "branch": "api-branch"},
            )
            assert r.status_code == 409
            assert r.json()["detail"]["code"] == "branch_exists"

            r = await client.post(
                "/repo/branch", json={"project": "alpha", "action": "bad"}
            )
            assert r.status_code == 400

            # Provision: no scripts configured -> skipped results, but
            # the contract still reports the resolved project + steps.
            r = await client.post(
                "/projects/provision", json={"project": "alpha"}
            )
            assert r.status_code == 200, r.text
            out = r.json()
            assert out["steps"] == ["setup_user", "setup_project"]
            assert out["results"][0]["skipped"] == "not configured"

            r = await client.post(
                "/projects/provision",
                json={"project": "alpha", "checkout": "alpha-2"},
            )
            assert r.status_code == 400

            r = await client.post(
                "/projects/provision",
                json={"project": "alpha", "steps": ["bogus"]},
            )
            assert r.status_code == 400

    run(go())
    run(broker.shutdown())


def test_repo_admin_requires_agent_users(env):
    """Legacy-mode brokers (no agent_users config) answer the
    structured no_agent_users code on every repo route."""
    broker, app, tmp_path = env

    async def go():
        async with make_client(app) as client:
            for path, body in (
                ("/repo/status", {"project": "alpha"}),
                ("/repo/sync",
                 {"project": "alpha", "direction": "source_to_agent"}),
                ("/repo/branch", {"project": "alpha", "action": "list"}),
                ("/repo/archive-dirty", {"project": "alpha"}),
                ("/projects/provision", {"project": "alpha"}),
                ("/exec", {"project": "alpha", "command": "true"}),
            ):
                r = await client.post(path, json=body)
                assert r.status_code == 400, (path, r.text)
                assert r.json()["detail"]["code"] == "no_agent_users"

    run(go())
    run(broker.shutdown())


def test_repo_admin_capability_advertised(env):
    """PUT /config advertises repo_admin so bluedirector can gate the
    new tools on sidecar version."""
    broker, app, tmp_path = env

    async def go():
        async with make_client(app) as client:
            r = await client.put("/config", json={})
            assert r.status_code == 200
            assert "repo_admin" in r.json()["capabilities"]
            assert "worktree" in r.json()["capabilities"]
            assert "worker_exec" in r.json()["capabilities"]

    run(go())
    run(broker.shutdown())


def test_config_roundtrip_includes_claude_path(env):
    """PUT /config accepts + reports claude_path; GET /config echoes
    the resolved path in the snapshot."""
    broker, app, tmp_path = env

    async def go():
        async with make_client(app) as client:
            r = await client.put(
                "/config",
                json={
                    "agent_users": {
                        "work": {"path": "~/projects", "projects": {}}
                    },
                    "claude_path": "/usr/local/libexec/blue-agent/claude",
                },
            )
            assert r.status_code == 200, r.text
            r = await client.get("/config")
            assert r.status_code == 200
            snap = r.json()
            assert (
                snap["claude_path"]
                == "/usr/local/libexec/blue-agent/claude"
            )

    run(go())
    run(broker.shutdown())


def test_backends_route_shape(env):
    """GET /backends — supported list + legacy-mode local statuses."""
    broker, app, tmp_path = env

    async def go():
        async with make_client(app) as client:
            r = await client.get("/backends")
            assert r.status_code == 200, r.text
            out = r.json()
            assert out["supported"] == [
                "devin",
                "claude",
                "echo",
                "opencode",
            ]
            assert out["agent_users_mode"] is False
            assert out["backends"]["devin"]["spawn"] == "local"
            assert out["backends"]["claude"]["auth"] in ("ok", "missing")
            assert out["backends"]["opencode"]["auth"] in (
                "ok",
                "missing",
                "unknown",
            )

    run(go())
    run(broker.shutdown())


def test_agent_backend_error_structured_400(env, monkeypatch):
    """AgentBackendError surfaces as 400 with the structured details
    dict (code/agent/agent_user/check)."""
    from blue_agent.broker import AgentBackendError

    broker, app, tmp_path = env

    async def fail_ready(self, lc):
        raise AgentBackendError(
            "agent_auth_missing",
            "no claude auth for 'work'",
            agent="claude",
            agent_user="work",
            check="auth",
        )

    monkeypatch.setattr(
        type(broker), "_check_backend_ready", fail_ready
    )

    # Stub _resolve_lifecycle to a synthetic lc — the real one raises
    # when cwd matches no configured project.
    from blue_agent.broker import _LifecycleContext

    async def fake_resolve(agent, cwd):
        user = type("U", (), {"name": "work", "projects": {},
                              "setup_scripts": {}})()
        proj = type("P", (), {"name": "x", "repo": "/r",
                              "branch": None, "setup_scripts": {},
                              "kind": None})()
        lc = _LifecycleContext(user, proj, tmp_path, cwd=str(tmp_path))
        lc.agent = agent
        return lc

    monkeypatch.setattr(broker, "_resolve_lifecycle", fake_resolve)

    async def go2():
        async with make_client(app) as client:
            r = await client.post(
                "/sessions",
                json={
                    "cwd": str(tmp_path),
                    "agent": "claude",
                    "prompt": "hi",
                },
            )
            assert r.status_code == 400, r.text
            d = r.json()["detail"]
            assert d["code"] == "agent_auth_missing"
            assert d["agent"] == "claude"
            assert d["agent_user"] == "work"
            assert d["check"] == "auth"

    run(go2())
    run(broker.shutdown())


def test_delete_detach_then_purge(env):
    """DELETE without flags detaches (journal resolvable); ?purge=true
    removes journal + index for real."""
    broker, app, tmp_path = env

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/sessions",
                json={"cwd": str(tmp_path), "agent": "devin",
                      "prompt": "x"},
            )
            blue_id = r.json()["blue_id"]

            r = await client.delete(f"/sessions/{blue_id}")
            assert r.status_code == 200
            r = await client.get(f"/sessions/{blue_id}")
            assert r.status_code == 200  # detached, still resolvable

            r = await client.delete(
                f"/sessions/{blue_id}", params={"purge": "true"}
            )
            assert r.status_code == 200
            assert r.json()["purged"] is True
            r = await client.get(f"/sessions/{blue_id}")
            assert r.status_code == 400

    run(go())
    run(broker.shutdown())


def test_purge_down_acp_proc_200(env):
    """?purge=true with a cli-side session whose devin acp proc is
    down still answers 200 — the broker starts the conn internally
    for the teardown instead of refusing."""
    from test_purge import FakeAcpConn

    broker, app, tmp_path = env

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/sessions",
                json={"cwd": str(tmp_path), "agent": "devin",
                      "prompt": "x"},
            )
            blue_id = r.json()["blue_id"]
            FakeSession.instances[0].store.set_cli_session_id(
                blue_id, "cli-api"
            )
            conn = FakeAcpConn()
            conn.proc.returncode = 1
            broker._devin_conns[("", "")] = conn

            r = await client.delete(
                f"/sessions/{blue_id}", params={"purge": "true"}
            )
            assert r.status_code == 200, r.text
            assert r.json()["purged"] is True
            assert conn.starts == 1
            assert conn.deleted == ["cli-api"]
            r = await client.get(f"/sessions/{blue_id}")
            assert r.status_code == 400

    run(go())
    run(broker.shutdown())


def test_purge_busy_session_409(env):
    """?purge=true on a session with a turn in flight answers 409 and
    keeps the journal."""
    broker, app, tmp_path = env
    broker._factories["devin"] = lambda blue_id, store, **kw: FakeSession(
        blue_id, store, auto_finish=False, adapter=kw.get("event_adapter")
    )

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/sessions",
                json={"cwd": str(tmp_path), "agent": "devin",
                      "prompt": "hold"},
            )
            blue_id = r.json()["blue_id"]

            r = await client.delete(
                f"/sessions/{blue_id}", params={"purge": "true"}
            )
            assert r.status_code == 409
            assert r.json()["detail"]["code"] == "session_busy"
            # Still resolvable — nothing was removed.
            r = await client.get(f"/sessions/{blue_id}")
            assert r.status_code == 200

            FakeSession.instances[0].finish()
            r = await client.delete(
                f"/sessions/{blue_id}", params={"purge": "true"}
            )
            assert r.status_code == 200
            r = await client.get(f"/sessions/{blue_id}")
            assert r.status_code == 400

    run(go())
    run(broker.shutdown())


def test_exec_runs_in_checkout_and_reports(tmp_path, monkeypatch):
    """POST /exec runs a shell command in the project's checkout and
    returns exit code + output; non-zero exits are results, not
    errors; cwd overrides resolve relative to the checkout."""
    broker, app, src, agent = _repo_env(tmp_path, monkeypatch)
    (agent / "sub").mkdir()

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/exec",
                json={"project": "alpha",
                      "command": "pwd; git rev-parse --is-inside-work-tree"},
            )
            assert r.status_code == 200, r.text
            out = r.json()
            assert out["exit_code"] == 0
            assert out["timed_out"] is False
            assert out["truncated"] is False
            lines = out["stdout"].split()
            assert Path(lines[0]).resolve() == agent.resolve()
            assert lines[1] == "true"
            assert out["agent_user"] == "work"

            r = await client.post(
                "/exec",
                json={"project": "alpha", "cwd": "sub",
                      "command": "pwd; echo oops >&2; exit 3"},
            )
            assert r.status_code == 200, r.text
            out = r.json()
            assert out["exit_code"] == 3
            assert Path(out["stdout"].strip()).resolve() == (
                agent / "sub"
            ).resolve()
            assert out["stderr"].strip() == "oops"

            r = await client.post(
                "/exec",
                json={"project": "alpha", "cwd": "missing", "command": "true"},
            )
            assert r.status_code == 400
            assert r.json()["detail"]["code"] == "cwd_missing"

            r = await client.post(
                "/exec", json={"project": "alpha", "command": "  "}
            )
            assert r.status_code == 400
            assert r.json()["detail"]["code"] == "invalid_command"

            r = await client.post(
                "/exec", json={"project": "nope", "command": "true"}
            )
            assert r.status_code == 400
            assert r.json()["detail"]["code"] == "unknown_project"

    run(go())
    run(broker.shutdown())


def test_exec_timeout_kills_and_output_is_bounded(tmp_path, monkeypatch):
    """A command past its timeout is killed (process group) and
    flagged; oversized output keeps a head+tail window."""
    broker, app, src, agent = _repo_env(tmp_path, monkeypatch)

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/exec",
                json={"project": "alpha", "timeout_s": 0.5,
                      "command": "echo start; sleep 30; echo never"},
            )
            assert r.status_code == 200, r.text
            out = r.json()
            assert out["timed_out"] is True
            assert out["exit_code"] != 0
            assert out["duration_s"] < 10
            assert "start" in out["stdout"]
            assert "never" not in out["stdout"]

            r = await client.post(
                "/exec",
                json={"project": "alpha",
                      "command": "echo HEAD; head -c 200000 /dev/zero "
                      "| tr '\\0' x; echo; echo TAIL"},
            )
            out = r.json()
            assert out["truncated"] is True
            assert out["stdout"].startswith("HEAD")
            assert out["stdout"].rstrip().endswith("TAIL")
            assert "bytes truncated" in out["stdout"]
            assert len(out["stdout"]) < 20000

            r = await client.post(
                "/exec",
                json={"project": "alpha", "command": "true",
                      "timeout_s": 0},
            )
            assert r.status_code == 400
            assert r.json()["detail"]["code"] == "invalid_timeout"

    run(go())
    run(broker.shutdown())


def test_exec_env_drops_secrets(tmp_path, monkeypatch):
    """The command sees the session allowlist minus credential-shaped
    vars — its output lands in the secretary's journal."""
    broker, app, src, agent = _repo_env(tmp_path, monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    monkeypatch.setenv("PKEEPER_IDENTITY_KEY", "pk-secret")
    monkeypatch.setenv("DEVIN_API_KEY", "dv-secret")

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/exec", json={"project": "alpha", "command": "env"}
            )
            assert r.status_code == 200, r.text
            env_out = r.json()["stdout"]
            assert "PATH=" in env_out
            for secret in ("sk-secret", "pk-secret", "dv-secret"):
                assert secret not in env_out

    run(go())
    run(broker.shutdown())


def test_processes_kill_endpoint(env, monkeypatch):
    """POST /processes/kill — per-pid verified kill via proc_sweep;
    results come back verbatim."""
    broker, app, tmp_path = env
    from blue_agent import proc_sweep

    seen = {}

    def _kill(entries, sig=15):
        seen["entries"] = entries
        seen["sig"] = sig
        return [{"pid": e["pid"], "status": "killed"} for e in entries]

    monkeypatch.setattr(proc_sweep, "kill_reported", _kill)

    async def go():
        async with make_client(app) as client:
            r = await client.post(
                "/processes/kill",
                json={
                    "processes": [
                        {"pid": 123, "start": "Mon Dec 14 10:00:00 2026"},
                        {"pid": 456},
                    ]
                },
            )
            assert r.status_code == 200, r.text
            assert r.json() == {
                "results": [
                    {"pid": 123, "status": "killed"},
                    {"pid": 456, "status": "killed"},
                ]
            }
            assert seen["sig"] == 15
            assert [e["pid"] for e in seen["entries"]] == [123, 456]

            r = await client.post(
                "/processes/kill",
                json={"processes": [{"pid": 1}], "signal": 9},
            )
            assert r.status_code == 200
            assert seen["sig"] == 9

            r = await client.post(
                "/processes/kill",
                json={"processes": [{"pid": 1}], "signal": 999},
            )
            assert r.status_code == 400
            r = await client.post(
                "/processes/kill", json={"processes": []}
            )
            assert r.status_code == 422

    run(go())
    run(broker.shutdown())
