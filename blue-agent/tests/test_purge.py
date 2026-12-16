"""Tests for BlueBroker.delete_session — the true session purge:
journal + index + remote CLI state removal, with preflight refusals
that leave every artifact intact."""
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blue_agent.broker import (
    BlueBroker,
    BlueError,
    PurgeUnavailableError,
    SessionBusyError,
)
from blue_agent.journal import SessionIndex, journal_path, read_events

from test_broker import FakeSession, make_broker

_LOOP = asyncio.new_event_loop()


def run(coro):
    return _LOOP.run_until_complete(coro)


class _Proc:
    """Live-process stub — delete_session only reads returncode."""

    def __init__(self, returncode=None):
        self.returncode = returncode


class FakeAcpConn:
    """AcpConnection stub: records session/delete calls."""

    def __init__(self, session_ids=()):
        self.proc = _Proc()
        self.loaded_sessions = set(session_ids)
        self.deleted: list[tuple[str, str]] = []
        self.unregistered: list[str] = []
        self.starts = 0
        self.start_error: Exception | None = None

    async def ensure_started(self):
        if self.start_error is not None:
            raise self.start_error
        self.starts += 1
        self.proc = _Proc()

    async def shutdown(self):
        self.proc.returncode = 0

    async def request(self, method, params=None):
        assert method == "session/delete"
        self.deleted.append(params["sessionId"])
        return {"result": {"deleted": True}}

    def unregister_session(self, blue_id):
        self.unregistered.append(blue_id)


def test_purge_unknown_session(tmp_path):
    broker, _ = make_broker(tmp_path)
    with pytest.raises(BlueError, match="unknown session"):
        run(broker.delete_session("devin-nope-000000"))
    run(broker.shutdown())


def test_purge_session_never_attached(tmp_path):
    """No cli_session_id yet → only journal + index are removed."""
    broker, index = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    path = journal_path(tmp_path, "devin", blue_id)
    assert path.is_file()

    res = run(broker.delete_session(blue_id))
    assert res["ok"] is True
    assert res["purged"] is True
    assert res["cli_session_id"] is None
    assert res["remote"] == {}
    assert not path.exists()
    assert index.get(blue_id) is None
    with pytest.raises(BlueError):
        run(broker.status(blue_id))
    run(broker.shutdown())


def test_purge_rejects_turn_in_flight(tmp_path):
    """A live running turn refuses the purge; journal + index stay."""
    broker, index = make_broker(tmp_path, agent="devin", auto_finish=False)
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="work")
    )
    with pytest.raises(SessionBusyError, match="turn in flight"):
        run(broker.delete_session(blue_id))
    # Everything intact.
    assert journal_path(tmp_path, "devin", blue_id).is_file()
    assert index.get(blue_id) is not None
    assert run(broker.status(blue_id))["state"] == "running"
    run(broker.shutdown())


def test_purge_rejects_detached_waiting_permission(tmp_path):
    """A detached journal whose tail waits on a permission refuses."""
    broker, index = make_broker(tmp_path, agent="devin", auto_finish=False)
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="work")
    )
    sess = FakeSession.instances[0]
    sess._fan("permission_request", {"request_id": "r1", "tool": "exec"})
    run(broker.close(blue_id))

    with pytest.raises(SessionBusyError, match="waiting on a permission"):
        run(broker.delete_session(blue_id))
    assert journal_path(tmp_path, "devin", blue_id).is_file()
    assert index.get(blue_id) is not None
    run(broker.shutdown())


def test_purge_devin_down_acp_starts_conn(tmp_path):
    """A cli-side Devin session purges fine when its ACP process is not
    running — the purge brings the stack up itself (ensure_started on
    the session's agent-user conn) instead of refusing."""
    broker, index = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    info = index.get(blue_id)
    index.register(
        blue_id,
        cwd=info["cwd"],
        agent=info["agent"],
        path=info["path"],
        agent_user="work",
    )
    FakeSession.instances[0].store.set_cli_session_id(blue_id, "cli-1")

    # Index learned the native id through the journal callback.
    assert index.get(blue_id)["cli_session_id"] == "cli-1"

    # Dead proc under the right agent_user: the purge restarts it and
    # deletes through it.
    conn = FakeAcpConn()
    conn.proc.returncode = 1
    broker._devin_conns[("work", "")] = conn

    res = run(broker.delete_session(blue_id))
    assert res["ok"] is True
    assert res["remote"] == {"devin": "deleted"}
    assert conn.starts == 1
    assert conn.deleted == ["cli-1"]
    assert not journal_path(tmp_path, "devin", blue_id).exists()
    assert index.get(blue_id) is None
    run(broker.shutdown())


def test_purge_devin_no_conn_gets_one(tmp_path, monkeypatch):
    """No conn registered for the agent user at all: the purge goes
    through _devin_connection to spawn one for the teardown."""
    broker, index = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    FakeSession.instances[0].store.set_cli_session_id(blue_id, "cli-2")
    assert not broker._devin_conns

    conn = FakeAcpConn()
    conn.proc.returncode = 1  # _devin_connection hands back a down conn
    monkeypatch.setattr(
        broker,
        "_devin_connection",
        lambda agent_user=None, conversation=None: conn,
    )

    res = run(broker.delete_session(blue_id))
    assert res["ok"] is True
    assert conn.starts == 1
    assert conn.deleted == ["cli-2"]
    assert index.get(blue_id) is None
    run(broker.shutdown())


def test_purge_devin_acp_start_failure_keeps_local(tmp_path):
    """When the devin acp proc cannot be started (no creds, missing
    binary, sudo denied) the purge still refuses as purge_unavailable
    — journal + index stay for a retry."""
    broker, index = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    FakeSession.instances[0].store.set_cli_session_id(blue_id, "cli-3")

    conn = FakeAcpConn()
    conn.proc.returncode = 1
    conn.start_error = RuntimeError("spawn check failed")
    broker._devin_conns[("", "")] = conn

    with pytest.raises(
        PurgeUnavailableError, match="could not be started"
    ):
        run(broker.delete_session(blue_id))
    assert journal_path(tmp_path, "devin", blue_id).is_file()
    assert index.get(blue_id) is not None

    # Once the stack can start the purge succeeds.
    conn.start_error = None
    res = run(broker.delete_session(blue_id))
    assert res["ok"] is True
    assert conn.deleted == ["cli-3"]
    assert index.get(blue_id) is None
    run(broker.shutdown())


def test_purge_devin_remote_and_local(tmp_path):
    """Live ACP: session/delete runs, then journal + index go."""
    broker, index = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    info = index.get(blue_id)
    index.register(
        blue_id,
        cwd=info["cwd"],
        agent=info["agent"],
        path=info["path"],
        agent_user="work",
    )
    FakeSession.instances[0].store.set_cli_session_id(blue_id, "cli-9")
    conn = FakeAcpConn(session_ids=["cli-9"])
    broker._devin_conns[("work", "")] = conn

    res = run(broker.delete_session(blue_id))
    assert res["ok"] is True
    assert res["cli_session_id"] == "cli-9"
    assert res["remote"] == {"devin": "deleted"}
    assert conn.deleted == ["cli-9"]
    assert conn.unregistered == ["cli-9"]
    assert not journal_path(tmp_path, "devin", blue_id).exists()
    assert index.get(blue_id) is None
    run(broker.shutdown())


def test_purge_devin_remote_failure_keeps_local(tmp_path):
    """A session/delete RPC failure aborts the purge as
    purge_unavailable — journal + index stay for a retry."""
    broker, index = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    FakeSession.instances[0].store.set_cli_session_id(blue_id, "cli-x")

    class FailingConn(FakeAcpConn):
        async def request(self, method, params=None):
            raise RuntimeError("acp exploded")

    broker._devin_conns[("", "")] = FailingConn()
    with pytest.raises(PurgeUnavailableError, match="session/delete"):
        run(broker.delete_session(blue_id))
    assert journal_path(tmp_path, "devin", blue_id).is_file()
    assert index.get(blue_id) is not None
    run(broker.shutdown())


def test_purge_devin_empty_agent_user_uses_default_conn(tmp_path):
    """Sessions without agent_user look up the default ('') conn."""
    broker, index = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    FakeSession.instances[0].store.set_cli_session_id(blue_id, "cli-d")
    conn = FakeAcpConn()
    broker._devin_conns[("", "")] = conn

    res = run(broker.delete_session(blue_id))
    assert res["ok"] is True
    assert conn.deleted == ["cli-d"]
    assert index.get(blue_id) is None
    run(broker.shutdown())


def test_purge_claude_removes_transcripts(tmp_path, monkeypatch):
    """Claude purge deletes every matching transcript under the
    configured projects dirs."""
    cfg = tmp_path / "claude_cfg"
    tdir = cfg / "projects" / "-home-user-repo"
    tdir.mkdir(parents=True)
    transcript = tdir / "cli-c.jsonl"
    transcript.write_text('{"type":"summary"}\n')
    # A second projects dir via $HOME fallback.
    home = tmp_path / "home"
    home_t = home / ".claude" / "projects" / "-tmp"
    home_t.mkdir(parents=True)
    transcript2 = home_t / "cli-c.jsonl"
    transcript2.write_text("{}\n")
    # Unrelated transcript survives.
    other = tdir / "other.jsonl"
    other.write_text("{}\n")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("HOME", str(home))

    broker, index = make_broker(tmp_path, agent="claude")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="claude", prompt="x")
    )
    FakeSession.instances[0].store.set_cli_session_id(blue_id, "cli-c")

    res = run(broker.delete_session(blue_id))
    assert res["ok"] is True
    assert res["remote"]["claude"] == "transcripts removed"
    assert set(res["remote"]["transcripts"]) == {
        str(transcript), str(transcript2)
    }
    assert not transcript.exists()
    assert not transcript2.exists()
    assert other.exists()
    assert index.get(blue_id) is None
    run(broker.shutdown())


def test_purge_detached_idle_session(tmp_path):
    """A closed devin session with no cli id purges cleanly."""
    broker, index = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    run(broker.close(blue_id))
    assert run(broker.status(blue_id))["state"] == "idle"
    res = run(broker.delete_session(blue_id))
    assert res["ok"] is True
    assert index.get(blue_id) is None
    run(broker.shutdown())


# -- orphaned journals (on disk, missing SessionIndex entry) ------------------


def _orphan(index, blue_id):
    """Drop the index entry but keep the journal — the state an index
    wipe leaves behind: listed by list_sessions, unresolvable by id."""
    index.unregister(blue_id)


def test_orphan_status_events_and_purge(tmp_path):
    """Journal on disk, no index entry: status/events resolve through
    the journal fallback (self-healing the index) and delete_session
    removes the journal."""
    broker, index = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    run(broker.close(blue_id))
    path = journal_path(tmp_path, "devin", blue_id)
    _orphan(index, blue_id)

    st = run(broker.status(blue_id))
    assert st["blue_id"] == blue_id
    assert st["state"] == "idle"
    # Resolution re-registered the missing index entry.
    assert index.get(blue_id)["path"] == str(path)

    events = run(broker.events(blue_id))
    assert [e["kind"] for e in events] == ["user_message", "turn_result"]

    _orphan(index, blue_id)  # lose the entry again — the purge heals
    res = run(broker.delete_session(blue_id))
    assert res["ok"] is True
    assert not path.exists()
    assert index.get(blue_id) is None
    with pytest.raises(BlueError, match="unknown session"):
        run(broker.status(blue_id))
    run(broker.shutdown())


def test_orphan_delete_rejects_turn_in_flight(tmp_path):
    """A live running orphan still refuses the purge."""
    broker, index = make_broker(tmp_path, agent="devin", auto_finish=False)
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="w")
    )
    _orphan(index, blue_id)
    with pytest.raises(SessionBusyError, match="turn in flight"):
        run(broker.delete_session(blue_id))
    assert journal_path(tmp_path, "devin", blue_id).is_file()
    # Resolution still healed the index before the refusal.
    assert index.get(blue_id) is not None
    run(broker.shutdown())


def test_orphan_delete_rejects_waiting_permission(tmp_path):
    """A detached orphan journal waiting on a permission refuses."""
    broker, index = make_broker(tmp_path, agent="devin", auto_finish=False)
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="w")
    )
    sess = FakeSession.instances[0]
    sess._fan("permission_request", {"request_id": "r1", "tool": "exec"})
    run(broker.close(blue_id))
    _orphan(index, blue_id)

    with pytest.raises(SessionBusyError, match="waiting on a permission"):
        run(broker.delete_session(blue_id))
    assert journal_path(tmp_path, "devin", blue_id).is_file()
    run(broker.shutdown())


def test_orphan_devin_purge_remote(tmp_path):
    """A healed devin orphan still purges CLI-side state — the healed
    index entry carries cli_session_id from the journal header."""
    broker, index = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    FakeSession.instances[0].store.set_cli_session_id(blue_id, "cli-o")
    run(broker.close(blue_id))
    _orphan(index, blue_id)
    conn = FakeAcpConn()
    broker._devin_conns[("", "")] = conn

    res = run(broker.delete_session(blue_id))
    assert res["ok"] is True
    assert res["cli_session_id"] == "cli-o"
    assert conn.deleted == ["cli-o"]
    assert index.get(blue_id) is None
    run(broker.shutdown())


def test_orphan_claude_purge(tmp_path):
    """A claude orphan with no cli_session_id deletes cleanly."""
    broker, index = make_broker(tmp_path, agent="claude")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="claude", prompt="x")
    )
    run(broker.close(blue_id))
    path = journal_path(tmp_path, "claude", blue_id)
    _orphan(index, blue_id)

    res = run(broker.delete_session(blue_id))
    assert res["ok"] is True
    assert not path.exists()
    assert index.get(blue_id) is None
    run(broker.shutdown())


def test_list_sessions_heals_orphan_index(tmp_path):
    """list_sessions re-registers a journal missing from the index —
    the id it reports stays addressable for status/delete."""
    broker, index = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    run(broker.close(blue_id))
    _orphan(index, blue_id)

    headers = run(broker.list_sessions(str(tmp_path)))
    assert any(h.get("blue_id") == blue_id for h in headers)
    assert index.get(blue_id)["path"] == str(
        journal_path(tmp_path, "devin", blue_id)
    )
    res = run(broker.delete_session(blue_id))
    assert res["ok"] is True
    run(broker.shutdown())
