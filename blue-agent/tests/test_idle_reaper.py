"""Tests for the broker's idle ACP conn reaper and the conn teardown
on delete_session: pooled `devin acp`/`echo-acp` procs die when unused
instead of lingering for the sidecar's whole lifetime."""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_broker import FakeSession, make_broker

_LOOP = asyncio.new_event_loop()


def run(coro):
    return _LOOP.run_until_complete(coro)


class _Proc:
    """Live-process stub — only returncode is read."""

    def __init__(self, returncode=None):
        self.returncode = returncode


class FakeAcpConn:
    """AcpConnection stub: live proc, stampable activity, recorded
    shutdowns and session/delete calls."""

    def __init__(self):
        self.proc = _Proc()
        self.last_activity = time.monotonic()
        self.loaded_sessions: set[str] = set()
        self.shutdowns = 0
        self.deleted: list[str] = []
        self.unregistered: list[str] = []

    async def ensure_started(self):
        self.proc = _Proc()

    async def shutdown(self):
        self.shutdowns += 1
        self.proc.returncode = 0

    async def request(self, method, params=None):
        assert method == "session/delete"
        self.deleted.append(params["sessionId"])
        return {"result": {"deleted": True}}

    def unregister_session(self, cli_sid):
        self.unregistered.append(cli_sid)


def _stale(conn):
    conn.last_activity = time.monotonic() - 9999
    return conn


# -- idle reaper sweep ---------------------------------------------------------


def test_sweep_reaps_idle_devin_conn(tmp_path):
    broker, _ = make_broker(tmp_path)
    conn = _stale(FakeAcpConn())
    broker._devin_conns[("", "")] = conn

    run(broker._sweep_idle_acp_conns())
    assert conn.shutdowns == 1
    assert broker._devin_conns == {}
    run(broker.shutdown())


def test_sweep_reaps_idle_echo_conn(tmp_path):
    broker, _ = make_broker(tmp_path)
    conn = _stale(FakeAcpConn())
    broker._echo_conns[""] = conn

    run(broker._sweep_idle_acp_conns())
    assert conn.shutdowns == 1
    assert broker._echo_conns == {}
    run(broker.shutdown())


def test_sweep_keeps_fresh_conn(tmp_path):
    """A conn under the idle timeout is left alone."""
    broker, _ = make_broker(tmp_path)
    conn = FakeAcpConn()
    broker._devin_conns[("", "")] = conn

    run(broker._sweep_idle_acp_conns())
    assert conn.shutdowns == 0
    assert broker._devin_conns[("", "")] is conn
    run(broker.shutdown())


def test_sweep_keeps_dead_proc_handle(tmp_path):
    """A conn whose proc already exited has nothing to kill — the lazy
    handle stays in the pool."""
    broker, _ = make_broker(tmp_path)
    conn = _stale(FakeAcpConn())
    conn.proc.returncode = 1
    broker._devin_conns[("", "")] = conn

    run(broker._sweep_idle_acp_conns())
    assert conn.shutdowns == 0
    assert broker._devin_conns[("", "")] is conn
    run(broker.shutdown())


def test_sweep_keeps_conn_with_running_session(tmp_path):
    """A turn in flight on a bound session protects the conn even past
    the idle timeout."""
    broker, _ = make_broker(tmp_path, agent="devin", auto_finish=False)
    run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="w")
    )
    conn = _stale(FakeAcpConn())
    broker._devin_conns[("", "")] = conn
    FakeSession.instances[0].conn = conn

    run(broker._sweep_idle_acp_conns())
    assert conn.shutdowns == 0
    assert broker._devin_conns[("", "")] is conn
    run(broker.shutdown())


def test_sweep_keeps_conn_with_pending_permission(tmp_path):
    """A bound session waiting on a permission (`_pending` set) counts
    as busy — same predicate delete_session uses."""
    broker, _ = make_broker(tmp_path, agent="devin")
    run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="w")
    )
    conn = _stale(FakeAcpConn())
    broker._devin_conns[("", "")] = conn
    sess = FakeSession.instances[0]
    sess.conn = conn
    sess._pending["r1"] = {}

    run(broker._sweep_idle_acp_conns())
    assert conn.shutdowns == 0
    assert broker._devin_conns[("", "")] is conn
    run(broker.shutdown())


def test_sweep_reaps_conn_with_idle_bound_session(tmp_path):
    """An idle live session bound to the conn does NOT protect it —
    it re-attaches via session/load on the lazy respawn."""
    broker, _ = make_broker(tmp_path, agent="devin")
    run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="w")
    )
    conn = _stale(FakeAcpConn())
    broker._devin_conns[("", "")] = conn
    FakeSession.instances[0].conn = conn

    run(broker._sweep_idle_acp_conns())
    assert conn.shutdowns == 1
    assert broker._devin_conns == {}
    run(broker.shutdown())


def test_sweep_disabled_at_zero_timeout(tmp_path):
    """acp_idle_timeout_s=0 disables the reaper entirely."""
    broker, _ = make_broker(tmp_path)
    broker._acp_idle_timeout_s = 0
    conn = _stale(FakeAcpConn())
    broker._devin_conns[("", "")] = conn

    run(broker._sweep_idle_acp_conns())
    assert conn.shutdowns == 0
    assert broker._devin_conns[("", "")] is conn
    run(broker.shutdown())


def test_reaper_task_starts_lazily_and_stops_on_shutdown(tmp_path):
    """_ensure_idle_reaper needs a running loop and a nonzero timeout;
    shutdown cancels the perpetual task instead of gathering forever."""
    broker, _ = make_broker(tmp_path)
    assert broker._acp_reaper_task is None

    async def go():
        broker._ensure_idle_reaper()
        assert broker._acp_reaper_task is not None
        assert not broker._acp_reaper_task.done()
        # Idempotent while running.
        broker._ensure_idle_reaper()

    run(go())
    task = broker._acp_reaper_task
    run(broker.shutdown())
    assert broker._acp_reaper_task is None
    assert task.done()


def test_reaper_task_not_started_when_disabled(tmp_path):
    broker, _ = make_broker(tmp_path)
    broker._acp_idle_timeout_s = 0

    async def go():
        broker._ensure_idle_reaper()

    run(go())
    assert broker._acp_reaper_task is None
    run(broker.shutdown())


# -- delete_session kills the conn --------------------------------------------


def test_purge_kills_unshared_conn(tmp_path):
    """Deleting the last live session bound to a conn shuts the proc
    down and drops it from the pool."""
    broker, index = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    FakeSession.instances[0].store.set_cli_session_id(blue_id, "cli-1")
    conn = FakeAcpConn()
    broker._devin_conns[("", "")] = conn
    FakeSession.instances[0].conn = conn

    res = run(broker.delete_session(blue_id))
    assert res["ok"] is True
    assert conn.deleted == ["cli-1"]
    assert conn.shutdowns == 1
    assert broker._devin_conns == {}
    run(broker.shutdown())


def test_purge_keeps_conn_with_live_sibling(tmp_path):
    """A second live session bound to the same conn keeps the proc —
    it multiplexes every session of the (agent_user, conversation)."""
    broker, index = make_broker(tmp_path, agent="devin")
    id1 = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="a")
    )
    id2 = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="b")
    )
    conn = FakeAcpConn()
    broker._devin_conns[("", "")] = conn
    FakeSession.instances[0].conn = conn
    FakeSession.instances[1].conn = conn
    FakeSession.instances[0].store.set_cli_session_id(id1, "cli-1")

    res = run(broker.delete_session(id1))
    assert res["ok"] is True
    assert conn.deleted == ["cli-1"]
    assert conn.shutdowns == 0
    assert broker._devin_conns[("", "")] is conn
    run(broker.shutdown())


def test_purge_kills_conn_despite_detached_sibling(tmp_path):
    """A journal-only sibling (closed entry, cli sid still in
    loaded_sessions) does not block the kill — it re-attaches lazily."""
    broker, index = make_broker(tmp_path, agent="devin")
    id1 = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="a")
    )
    id2 = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="b")
    )
    FakeSession.instances[0].store.set_cli_session_id(id1, "cli-1")
    conn = FakeAcpConn()
    conn.loaded_sessions.update({"cli-1", "cli-2"})
    broker._devin_conns[("", "")] = conn
    FakeSession.instances[0].conn = conn
    FakeSession.instances[1].conn = conn
    run(broker.close(id2))

    res = run(broker.delete_session(id1))
    assert res["ok"] is True
    assert conn.shutdowns == 1
    assert broker._devin_conns == {}
    run(broker.shutdown())


def test_purge_conn_brought_up_for_delete_is_killed(tmp_path, monkeypatch):
    """A conn spawned by the purge itself (proc was down) goes back
    down right after session/delete — no lingering stack."""
    broker, index = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    FakeSession.instances[0].store.set_cli_session_id(blue_id, "cli-9")

    conn = FakeAcpConn()
    conn.proc.returncode = 1  # down: the purge restarts it
    monkeypatch.setattr(
        broker,
        "_devin_connection",
        lambda agent_user=None, conversation=None: conn,
    )

    res = run(broker.delete_session(blue_id))
    assert res["ok"] is True
    assert conn.deleted == ["cli-9"]
    assert conn.shutdowns == 1
    run(broker.shutdown())


# -- config flow ----------------------------------------------------------------


def test_acp_idle_timeout_config_flow(tmp_path):
    """The kwarg lands on the broker, reports in the config snapshot,
    and update_config retunes it — 0 disables the reaper."""
    broker, _ = make_broker(tmp_path)
    assert broker._acp_idle_timeout_s == 1800.0
    assert broker.config_snapshot()["acp_idle_timeout_s"] == 1800.0

    out = run(broker.update_config(acp_idle_timeout_s=5))
    assert out["changed"] is True
    assert out["acp_idle_timeout_s"] == 5.0
    assert broker._acp_idle_timeout_s == 5.0
    # update_config ran inside a loop with a nonzero timeout — the
    # reaper is up.
    assert broker._acp_reaper_task is not None

    out = run(broker.update_config(acp_idle_timeout_s=0))
    assert broker._acp_idle_timeout_s == 0.0
    # Absent key preserves the current value.
    out = run(broker.update_config())
    assert out["acp_idle_timeout_s"] == 0.0
    assert out["changed"] is False
    run(broker.shutdown())
