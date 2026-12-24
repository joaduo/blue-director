"""Claude backend selection tests — lifecycle routing parity with
devin, per-backend setup_user dedupe, the isolated spawn factory,
readiness probes (before checkout mutation) and backend_statuses."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blue_agent import broker as broker_mod
from blue_agent.broker import AgentBackendError
from blue_agent.journal import SessionIndex

from test_agent_users import (  # noqa: F401  (reuse fixtures/helpers)
    _LOOP,
    _script,
    agent_users_cfg,
    fake_homes,
    project_dir,
    run,
)
from test_broker import FakeSession


def make_claude_broker(tmp_path, homes, *, scripts=None, users=None, **kw):
    """Broker with both backends registered; devin_path is a fake."""
    index = SessionIndex(tmp_path / "state" / "index.json")
    factories = {
        "devin": lambda blue_id, store, **fkw: FakeSession(
            blue_id, store, adapter=fkw.get("event_adapter")
        ),
        "claude": lambda blue_id, store, **fkw: FakeSession(
            blue_id, store, adapter=fkw.get("event_adapter")
        ),
    }
    return broker_mod.BlueBroker(
        index=index,
        session_factories=factories,
        agent_users=users or agent_users_cfg(tmp_path),
        agent_user_scripts=scripts or {},
        devin_path="/opt/devin/bin/devin",
        **kw,
    )


def test_claude_resolves_lifecycle(tmp_path, fake_homes, monkeypatch):
    """A claude dispatch resolves the same (agent_user, project)
    lifecycle as devin — containment and journal metadata included."""
    import json

    from blue_agent.journal import journal_path

    monkeypatch.setattr(
        broker_mod.BlueBroker, "_check_backend_ready", _noop_ready
    )
    broker = make_claude_broker(tmp_path, fake_homes)
    cwd = project_dir(fake_homes)
    os.makedirs(cwd, exist_ok=True)
    blue_id = run(
        broker.create_session(cwd=cwd, agent="claude", prompt="hi")
    )
    assert blue_id.startswith("claude-")
    header = json.loads(
        journal_path(cwd, "claude", blue_id).read_text().splitlines()[0]
    )
    assert header["agent_user"] == "work"
    run(broker.shutdown())


def test_setup_user_dedupes_per_backend(tmp_path, fake_homes, monkeypatch):
    """setup_user runs once for devin AND once for claude on the same
    agent user — the dedupe key is (backend, user), not just user."""
    capture = tmp_path / "capture.log"
    monkeypatch.setenv("CAPTURE_FILE", str(capture))
    s = _script(
        tmp_path / "su.sh",
        'echo "$AGENT_BACKEND|$AGENT_CLI_PATH|$AGENT_USER" >> "$CAPTURE_FILE"',
    )
    broker = make_claude_broker(tmp_path, fake_homes, scripts={"setup_user": s})
    cwd = project_dir(fake_homes)
    os.makedirs(cwd, exist_ok=True)
    # Patch the readiness gate so claude dispatch reaches _run_setup.
    monkeypatch.setattr(
        broker_mod.BlueBroker, "_check_backend_ready", _noop_ready
    )
    run(broker.create_session(cwd=cwd, agent="devin", prompt="a"))
    run(broker.create_session(cwd=cwd, agent="claude", prompt="b"))
    run(broker.create_session(cwd=cwd, agent="devin", prompt="c"))
    lines = capture.read_text().splitlines()
    backends = [l.split("|")[0] for l in lines]
    assert sorted(backends) == ["claude", "devin"]
    for l in lines:
        assert l.split("|")[2] == "work"
        assert l.split("|")[1]  # AGENT_CLI_PATH non-empty
    run(broker.shutdown())


async def _noop_ready(self, lc):
    return None


def _install_fake_claude_tooling(monkeypatch, tmp_path):
    """Point the libexec constants at executable tmp stubs and patch
    _exec_probe — returns a dict of scripted (rc, out, err) keyed by
    the LAST argv element probed."""
    shim = tmp_path / "claude-sdk-runas"
    wrapper = tmp_path / "claude-acp"
    probe = tmp_path / "claude-auth-check"
    for p in (shim, wrapper, probe):
        p.write_text("#!/bin/sh\nexit 0\n")
        p.chmod(0o755)
    monkeypatch.setattr(broker_mod, "CLAUDE_RUNAS_SHIM", str(shim))
    monkeypatch.setattr(broker_mod, "CLAUDE_ACP_WRAPPER", str(wrapper))
    monkeypatch.setattr(broker_mod, "CLAUDE_AUTH_PROBE", str(probe))
    return str(shim), str(wrapper), str(probe)


def test_readiness_fails_before_checkout_mutation(
    tmp_path, fake_homes, monkeypatch
):
    """Missing shim -> AgentBackendError(agent_not_ready) and the
    project dir is never created (no checkout mutation)."""
    _install_fake_claude_tooling(monkeypatch, tmp_path)
    monkeypatch.setattr(broker_mod, "CLAUDE_RUNAS_SHIM", str(tmp_path / "gone"))
    broker = make_claude_broker(tmp_path, fake_homes)
    cwd = project_dir(fake_homes)
    with pytest.raises(AgentBackendError) as ei:
        run(broker.create_session(cwd=cwd, agent="claude", prompt="x"))
    assert ei.value.details["code"] == "agent_not_ready"
    assert ei.value.details["agent"] == "claude"
    assert ei.value.details["agent_user"] == "work"
    assert not os.path.exists(cwd)
    run(broker.shutdown())


def test_readiness_spawn_and_auth_failures(
    tmp_path, fake_homes, monkeypatch
):
    """Spawn probe rc!=0 -> agent_not_ready/check=spawn; auth probe
    rc!=0 -> agent_auth_missing/check=auth."""
    _install_fake_claude_tooling(monkeypatch, tmp_path)
    broker = make_claude_broker(tmp_path, fake_homes)
    cwd = project_dir(fake_homes)

    async def spawn_fail(argv, *a, **k):
        if argv[-1].endswith("claude-auth-check"):
            return 0, "ok", ""
        return 1, "", "sudo: denied"

    monkeypatch.setattr(
        broker_mod.BlueBroker, "_exec_probe", staticmethod(spawn_fail)
    )
    with pytest.raises(AgentBackendError) as ei:
        run(broker.create_session(cwd=cwd, agent="claude", prompt="x"))
    assert ei.value.details["code"] == "agent_not_ready"
    assert ei.value.details["check"] == "spawn"
    assert not os.path.exists(cwd)

    async def auth_fail(argv, *a, **k):
        if argv[-1].endswith("claude-auth-check"):
            return 1, "", "no auth"
        return 0, "1.0.0", ""

    monkeypatch.setattr(
        broker_mod.BlueBroker, "_exec_probe", staticmethod(auth_fail)
    )
    with pytest.raises(AgentBackendError) as ei:
        run(broker.create_session(cwd=cwd, agent="claude", prompt="x"))
    assert ei.value.details["code"] == "agent_auth_missing"
    assert ei.value.details["check"] == "auth"
    assert not os.path.exists(cwd)
    run(broker.shutdown())


def test_claude_spawn_factory_sets_runas(tmp_path, fake_homes, monkeypatch):
    """Under agent_users the client_factory repoints cli_path at the
    runas shim and exports BLUE_AGENT_RUN_AS/CLAUDE_PATH."""
    shim, wrapper, _ = _install_fake_claude_tooling(monkeypatch, tmp_path)
    seen = {}

    class FakeSDK:
        def __init__(self, options):
            seen["cli_path"] = options.cli_path
            seen["env"] = dict(options.env)
            seen["stderr"] = options.stderr

        async def connect(self):
            return None

        async def query(self, *a, **k):
            return None

        async def receive_messages(self):
            return
            yield  # pragma: no cover

        async def disconnect(self):
            return None

    # The factory imports ClaudeSDKClient lazily — patch it in the
    # SDK package namespace.
    import claude_agent_sdk

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", FakeSDK)
    broker = make_claude_broker(tmp_path, fake_homes)
    factory = broker._claude_spawn_factory("work")

    class Opts:
        cli_path = "/sdk/bundled/claude"
        env = None
        stderr = None

    client = factory(Opts())
    assert seen["cli_path"] == shim
    assert seen["env"]["BLUE_AGENT_RUN_AS"] == "work"
    assert seen["env"]["BLUE_AGENT_CLAUDE_PATH"] == broker._cli_path_for(
        "claude", "work"
    )
    run(broker.shutdown())


def test_backend_statuses_reports_users(tmp_path, fake_homes, monkeypatch):
    """backend_statuses() -> supported list + per-user spawn/auth for
    each backend (the /backends payload shape)."""
    _install_fake_claude_tooling(monkeypatch, tmp_path)
    devin_wrap = tmp_path / "devin-acp"
    devin_wrap.write_text("#!/bin/sh\nexit 0\n")
    devin_wrap.chmod(0o755)
    monkeypatch.setattr(broker_mod, "DEFAULT_ACP_WRAPPER", str(devin_wrap))

    async def ok_probe(argv, *a, **k):
        return 0, "v1\n", ""

    monkeypatch.setattr(
        broker_mod.BlueBroker, "_exec_probe", staticmethod(ok_probe)
    )
    broker = make_claude_broker(tmp_path, fake_homes)
    out = run(broker.backend_statuses())
    assert out["supported"] == ["devin", "claude", "echo", "opencode"]
    assert out["agent_users_mode"] is True
    # echo is credential-free tooling — flat readiness, no per-user
    # probes.
    assert out["backends"]["echo"]["spawn"] == "local"
    assert out["backends"]["echo"]["auth"] == "ok"
    for agent in ("devin", "claude", "opencode"):
        st = out["backends"][agent]
        assert set(st["users"]) == {"myuser", "work"}
        assert st["users"]["work"]["spawn"] == "ok"
        # devin auth probes the broker's own env (may be missing in
        # tests); opencode's auth store check degrades to "unknown"
        # on uninspectable homes; claude auth goes through the
        # (stubbed ok) probe.
        assert st["users"]["work"]["auth"] in ("ok", "missing", "unknown")
    assert out["backends"]["claude"]["users"]["work"]["auth"] == "ok"
    run(broker.shutdown())


def test_legacy_statuses_uses_local_env(tmp_path, monkeypatch):
    """No agent_users -> legacy report: spawn='local' + env auth."""
    broker = broker_mod.BlueBroker(
        index=SessionIndex(tmp_path / "i.json"),
        session_factories={},
        agent_users=None,
        devin_path="/opt/devin/bin/devin",
    )
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    out = run(broker.backend_statuses())
    assert out["agent_users_mode"] is False
    assert out["backends"]["claude"]["spawn"] == "local"
    assert out["backends"]["claude"]["auth"] in ("ok", "missing")
    run(broker.shutdown())


def test_claude_spawn_factory_masks_env(tmp_path, fake_homes, monkeypatch):
    """The SDK merges options.env OVER os.environ — so the factory's
    env map must carry every inherited name, non-allowlisted values
    emptied. Sidecar creds (PKEEPER_*, off-allowlist *_KEY/_TOKEN)
    reach the CLI as "", not as their real values."""
    seen = {}

    class FakeSDK:
        def __init__(self, options):
            seen["env"] = dict(options.env)

        async def connect(self):
            return None

        async def query(self, *a, **k):
            return None

        async def receive_messages(self):
            return
            yield  # pragma: no cover

        async def disconnect(self):
            return None

    import claude_agent_sdk

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", FakeSDK)
    monkeypatch.setenv("PKEEPER_IDENTITY_KEY", "sidecar-ik")
    monkeypatch.setenv("PKEEPER_SERVER_URL", "http://127.0.0.1:3000")
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.setenv("SOME_TOKEN", "t")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/cc")

    broker = make_claude_broker(tmp_path, fake_homes)

    class Opts:
        cli_path = "/sdk/bundled/claude"
        env = None
        stderr = None

    # Legacy/same-user path (no agent_user) — masked env still applies.
    factory = broker._claude_spawn_factory(None)
    factory(Opts())
    env = seen["env"]
    for leaked in (
        "PKEEPER_IDENTITY_KEY",
        "PKEEPER_SERVER_URL",
        "GEMINI_API_KEY",
        "SOME_TOKEN",
    ):
        assert env[leaked] == "", leaked
    assert env["ANTHROPIC_API_KEY"] == "sk-ant"
    assert env["CLAUDE_CONFIG_DIR"] == "/cc"
    # Explicit options.env values still override the mask.
    Opts.env = {"ANTHROPIC_API_KEY": "from-opts"}
    factory(Opts())
    assert seen["env"]["ANTHROPIC_API_KEY"] == "from-opts"
    run(broker.shutdown())


def test_claude_spawn_factory_marks_sandbox_as_root(
    tmp_path, fake_homes, monkeypatch
):
    """A uid-0 broker (dockerized self-user runtimes exec claude as
    root) exports IS_SANDBOX=1 so the CLI accepts bypassPermissions
    as root; non-root brokers leave it unset."""
    seen = {}

    class FakeSDK:
        def __init__(self, options):
            seen["env"] = dict(options.env)

        async def connect(self):
            return None

        async def query(self, *a, **k):
            return None

        async def receive_messages(self):
            return
            yield  # pragma: no cover

        async def disconnect(self):
            return None

    import claude_agent_sdk

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", FakeSDK)
    monkeypatch.delenv("IS_SANDBOX", raising=False)
    broker = make_claude_broker(tmp_path, fake_homes)

    class Opts:
        cli_path = "/sdk/bundled/claude"
        env = None
        stderr = None

    factory = broker._claude_spawn_factory(None)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    factory(Opts())
    assert seen["env"]["IS_SANDBOX"] == "1"
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    factory(Opts())
    assert "IS_SANDBOX" not in seen["env"]
    run(broker.shutdown())
