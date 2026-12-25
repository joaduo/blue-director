"""OpenCode backend tests — mode mapping (every bypass-ish alias
collapses onto `build`), opencode_path resolution, the pooled
`opencode acp` connection (same (agent_user, conversation) keying as
devin), the default session factory, and the purge/models paths that
share devin's conn plumbing."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blue_agent.broker import BlueBroker, BlueError
from blue_agent.journal import SessionIndex, create_journal
from opencode_acp import OpencodeConnection, OpencodeSession

from test_agent_users import (  # noqa: F401  (reuse fixtures/helpers)
    _LOOP,
    agent_users_cfg,
    fake_homes,
    run,
)
from test_broker import FakeSession
from test_idle_reaper import FakeAcpConn


def make_opencode_broker(tmp_path, homes=None, *, users=None, **kw):
    index = SessionIndex(tmp_path / "state" / "index.json")
    kw.setdefault("session_factories", {})
    return BlueBroker(
        index=index,
        agent_users=(
            users if users is not None else agent_users_cfg(tmp_path)
        ),
        devin_path="/opt/devin/bin/devin",
        **kw,
    )


# -- mode mapping ------------------------------------------------------------------


def test_opencode_modes(tmp_path):
    broker = BlueBroker(
        index=SessionIndex(tmp_path / "i.json"), session_factories={}
    )
    n = broker._normalize_permission
    # Unattended default is build — OpenCode's full-execution mode.
    assert n("opencode", None)["mode"] == "build"
    # Every cross-backend "unattended" spelling maps onto build so a
    # shared permission.mode config keeps working.
    for alias in (
        "bypass",
        "bypassPermissions",
        "accept-edits",
        "acceptEdits",
        "auto-accept",
        "default",
        "normal",
        "smart",
        "ask",
    ):
        assert n("opencode", {"mode": alias})["mode"] == "build"
    assert n("opencode", {"mode": "plan"})["mode"] == "plan"
    with pytest.raises(BlueError, match="invalid permission mode"):
        n("opencode", {"mode": "yolo"})


# -- cli path resolution -------------------------------------------------------------


def test_opencode_path_config_override(tmp_path, fake_homes):
    broker = make_opencode_broker(
        tmp_path, fake_homes, opencode_path="/opt/oc/bin/opencode"
    )
    assert (
        broker._cli_path_for("opencode", "work")
        == "/opt/oc/bin/opencode"
    )
    run(broker.shutdown())


def test_opencode_path_user_install(tmp_path, fake_homes):
    broker = make_opencode_broker(tmp_path, fake_homes)
    home = fake_homes["work"]
    # The canonical `opencode.ai/install` landing spot wins over the
    # ~/.local/bin symlink and the shared libexec install.
    canonical = os.path.join(home, ".opencode", "bin", "opencode")
    os.makedirs(os.path.dirname(canonical))
    open(canonical, "w").close()
    assert broker._cli_path_for("opencode", "work") == canonical
    run(broker.shutdown())


def test_opencode_path_local_bin_fallback(tmp_path, fake_homes):
    broker = make_opencode_broker(tmp_path, fake_homes)
    home = fake_homes["work"]
    local = os.path.join(home, ".local", "bin", "opencode")
    os.makedirs(os.path.dirname(local))
    open(local, "w").close()
    assert broker._cli_path_for("opencode", "work") == local
    run(broker.shutdown())


# -- pooled connection ----------------------------------------------------------------


def test_opencode_conn_pool_per_conversation(tmp_path, fake_homes):
    """Same keying as devin's: (agent_user, conversation) — the conv
    binding rides the proc env so bound sessions get their own proc."""
    broker = make_opencode_broker(tmp_path, fake_homes)
    plain = broker._opencode_connection("work")
    assert isinstance(plain, OpencodeConnection)
    assert plain is broker._opencode_connection("work")
    assert plain.run_as == "work"
    bound = broker._opencode_connection("work", "2026-01-01#003")
    assert bound is not plain
    assert bound is broker._opencode_connection("work", "2026-01-01#003")
    assert bound.run_as == "work"
    assert bound.child_env()["BLUE_CONVERSATION_ID"] == "2026-01-01#003"
    assert "BLUE_CONVERSATION_ID" not in plain.child_env()
    other = broker._opencode_connection("myuser")
    assert other is not plain
    assert other.run_as == "myuser"
    run(broker.shutdown())


def test_opencode_conn_host_single(tmp_path, monkeypatch):
    """No agent_users -> legacy mode: no run_as, shared conn."""
    # Empty caller home -> no per-user install -> PATH lookup fallback.
    monkeypatch.setattr(
        "blue_agent.agent_users.Path.home", lambda: tmp_path
    )
    broker = BlueBroker(
        index=SessionIndex(tmp_path / "i.json"), session_factories={}
    )
    conn = broker._opencode_connection()
    assert isinstance(conn, OpencodeConnection)
    assert conn.run_as is None
    assert conn.bin_path == "opencode"  # PATH lookup fallback
    run(broker.shutdown())


# -- session factory -------------------------------------------------------------------


def test_opencode_default_factory(tmp_path, fake_homes):
    """The default factory binds OpencodeSession over the pooled
    conn — build/plan modes, no revert/fork extension."""
    broker = make_opencode_broker(tmp_path, fake_homes)
    factory = broker._default_factory("opencode", "work", "conv-1")
    store = create_journal(
        str(tmp_path), "opencode", "opencode-x-1"
    )
    sess = factory(
        "opencode-x-1",
        store,
        cwd=str(tmp_path),
        permission_timeout=60,
        event_adapter=None,
    )
    assert isinstance(sess, OpencodeSession)
    assert sess.VALID_MODES == ("build", "plan")
    assert sess.list_steps is None
    assert sess.fork_from_step is None
    assert sess.conn is broker._opencode_connection("work", "conv-1")
    run(broker.shutdown())


# -- models + purge sharing the conn pool -----------------------------------------------


def test_models_use_pooled_opencode_conn(tmp_path, fake_homes):
    """models() reads configOptions off any pooled opencode conn that
    already learned them — no spawn needed."""
    broker = make_opencode_broker(tmp_path, fake_homes)
    conn = FakeAcpConn()
    conn.model_options = [
        {"value": "opencode/m1", "name": "M One"},
        {"value": "opencode/m2", "name": "M Two"},
    ]
    conn.model_default = "opencode/m1"
    broker._opencode_conns[("work", "")] = conn
    rep = run(broker.models("opencode", agent_user="work"))
    assert rep["source"] == "acp"
    assert rep["live_switch"] is True
    assert rep["default"] == "opencode/m1"
    assert [m["value"] for m in rep["models"]] == [
        "opencode/m1",
        "opencode/m2",
    ]
    run(broker.shutdown())


def test_purge_opencode_session(tmp_path, fake_homes):
    """delete_session drives session/delete through the pooled
    opencode conn — same remote-first path as devin."""
    FakeSession.instances = []
    factories = {
        "opencode": lambda blue_id, store, **kw: FakeSession(
            blue_id, store, adapter=kw.get("event_adapter")
        )
    }
    broker = BlueBroker(
        index=SessionIndex(tmp_path / "i.json"),
        session_factories=factories,
    )
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="opencode", prompt="x"
        )
    )
    FakeSession.instances[0].store.set_cli_session_id(blue_id, "oc-1")
    conn = FakeAcpConn()
    broker._opencode_conns[("", "")] = conn
    FakeSession.instances[0].conn = conn

    res = run(broker.delete_session(blue_id))
    assert res["ok"] is True
    assert conn.deleted == ["oc-1"]
    assert conn.shutdowns == 1
    assert broker._opencode_conns == {}
    run(broker.shutdown())


def test_legacy_statuses_opencode(tmp_path, monkeypatch):
    """No agent_users -> opencode readiness is a local-env check:
    spawn='local' + the auth-store/env probe."""
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    # Empty caller home -> no per-user install -> PATH lookup fallback.
    monkeypatch.setattr(
        "blue_agent.agent_users.Path.home", lambda: tmp_path
    )
    broker = BlueBroker(
        index=SessionIndex(tmp_path / "i.json"), session_factories={}
    )
    out = run(broker.backend_statuses())
    st = out["backends"]["opencode"]
    assert st["spawn"] == "local"
    assert st["cli_path"] == "opencode"
    assert st["auth"] in ("ok", "missing", "unknown")
    run(broker.shutdown())
