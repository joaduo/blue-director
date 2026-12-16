"""Post-turn process sweep — proc_sweep filtering/kill verification
and the broker's two sweeps (per-agent tree after every terminal
frame, per-uid at last-agent-out) journaled as `leftover_processes`
and fanned to live subscribers."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from blue_agent import proc_sweep
from blue_agent.broker import LEFTOVER_PROCESSES_EVENT
from blue_agent.journal import journal_path, read_events
from test_broker import FakeSession, make_broker, run


class _Proc:
    def __init__(self, pid):
        self.pid = pid
        self.returncode = None


class _Conn:
    def __init__(self, pid):
        self.proc = _Proc(pid)


def _attach_conn(sess, pid):
    sess.conn = _Conn(pid)


def _leftover(pid=4321, user="agent-x"):
    return {
        "pid": pid,
        "ppid": 1,
        "user": user,
        "start": "Mon Dec 14 10:00:00 2026",
        "kind": "vite",
        "ports": [5173],
        "cmd": "vite --port 5173",
    }


def _journal_events(tmp_path, agent, blue_id):
    path = journal_path(tmp_path, agent, blue_id)
    return list(read_events(path, 0))


def _events_kind(tmp_path, agent, blue_id, kind):
    return [
        e for e in _journal_events(tmp_path, agent, blue_id)
        if e["kind"] == kind
    ]


async def _settle(n=50, pause=0.005):
    for _ in range(n):
        await asyncio.sleep(pause)


def _mk(tmp_path, **sweep):
    """broker + first session with auto_finish off — the turn ends
    only via an explicit sess.finish() inside the test's loop."""
    broker, index = make_broker(tmp_path, auto_finish=False)
    for k, v in sweep.items():
        setattr(broker, f"_{k}", v)
    return broker, index


# -- proc_sweep filtering ---------------------------------------------------


def _proc(pid, cmd, user="u", ppid=1, start="s"):
    return {"pid": pid, "ppid": ppid, "user": user,
            "start": start, "cmd": cmd}


def test_collect_matches_devserver_patterns(monkeypatch):
    table = [
        _proc(10, "vite --port 5173"),
        _proc(11, "sleep 99"),
        _proc(12, "grep vite something"),
        _proc(13, "node server.js"),
        _proc(14, "node idle-script.js"),
    ]
    monkeypatch.setattr(
        proc_sweep, "listen_ports",
        lambda sudo=False: {10: [5173], 13: [3000]},
    )
    out = proc_sweep._collect({10, 11, 12, 13, 14}, table)
    by_pid = {e["pid"]: e for e in out}
    assert sorted(by_pid) == [10, 13]
    assert by_pid[10]["kind"] == "vite"
    assert by_pid[10]["ports"] == [5173]
    # A dev-runtime binary only counts while it holds a LISTEN port.
    assert by_pid[13]["kind"] == "node"


def test_collect_ignore_patterns_veto(monkeypatch):
    table = [_proc(10, "vite --port 5173")]
    monkeypatch.setattr(proc_sweep, "listen_ports", lambda sudo=False: {})
    out = proc_sweep._collect(
        {10}, table, ignore_patterns=[r"vite --port 5173"]
    )
    assert out == []


def test_descendants_walk():
    table = [
        _proc(1, "init", ppid=0),
        _proc(2, "conn", ppid=1),
        _proc(3, "child", ppid=2),
        _proc(4, "grandchild", ppid=3),
        _proc(5, "sibling", ppid=1),
    ]
    assert sorted(proc_sweep.descendants(2, table)) == [3, 4]


def test_kill_reported_verifies_start(monkeypatch):
    killed = []

    def _proc_stub(pid):
        if pid == 2:
            return None
        return _proc(pid, "vite", user="me",
                   start="Mon Dec 14 10:00:00 2026")

    monkeypatch.setattr(proc_sweep, "proc", _proc_stub)
    monkeypatch.setattr(proc_sweep, "_me", lambda: "me")
    monkeypatch.setattr(
        proc_sweep.os, "kill", lambda pid, sig: killed.append(pid)
    )
    out = proc_sweep.kill_reported(
        [
            {"pid": 1, "start": "Mon Dec 14 10:00:00 2026"},
            {"pid": 1, "start": "different boot"},   # stale pid reuse
            {"pid": 2, "start": "Mon Dec 14 10:00:00 2026"},
        ]
    )
    assert out == [
        {"pid": 1, "status": "killed"},
        {"pid": 1, "status": "stale"},
        {"pid": 2, "status": "gone"},
    ]
    assert killed == [1]


def test_kill_reported_start_normalization(monkeypatch):
    killed = []
    monkeypatch.setattr(
        proc_sweep, "proc",
        lambda pid: _proc(pid, "vite", user="me", start="  a  b   c "),
    )
    monkeypatch.setattr(proc_sweep, "_me", lambda: "me")
    monkeypatch.setattr(
        proc_sweep.os, "kill", lambda pid, sig: killed.append(pid)
    )
    out = proc_sweep.kill_reported([{"pid": 9, "start": "a b c"}])
    assert out == [{"pid": 9, "status": "killed"}]
    assert killed == [9]


# -- broker post-turn sweep ---------------------------------------------------


def test_terminal_frame_sweeps_agent_tree(tmp_path, monkeypatch):
    broker, _index = _mk(tmp_path, process_sweep_settle_s=0)
    calls = []
    monkeypatch.setattr(
        proc_sweep, "sweep_tree",
        lambda root, **kw: calls.append(root) or [_leftover()],
    )
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="x"
        )
    )
    sess = FakeSession.instances[0]
    _attach_conn(sess, 9876)
    q = sess.subscribe()

    async def go():
        sess.finish()
        await _settle()

    run(go())
    assert calls == [9876]
    hits = _events_kind(
        tmp_path, "devin", blue_id, LEFTOVER_PROCESSES_EVENT
    )
    assert len(hits) == 1
    data = hits[0]["data"]
    assert data["scope"] == "agent"
    assert data["processes"][0]["pid"] == 4321
    assert data["processes"][0]["ports"] == [5173]
    # Live fanout — the frame reaches subscribers with its seq.
    assert q.get_nowait()["kind"] == "turn_result"
    frame = q.get_nowait()
    assert frame["kind"] == LEFTOVER_PROCESSES_EVENT
    assert frame["seq"] > 0
    assert frame["data"]["scope"] == "agent"


def test_sweep_disabled_by_config(tmp_path, monkeypatch):
    broker, _index = _mk(
        tmp_path,
        process_sweep_enabled=False,
        process_sweep_settle_s=0,
    )
    called = []
    monkeypatch.setattr(
        proc_sweep, "sweep_tree", lambda root, **kw: called.append(root)
    )
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="x"
        )
    )
    sess = FakeSession.instances[0]
    _attach_conn(sess, 9876)

    async def go():
        sess.finish()
        await _settle()

    run(go())
    assert called == []
    assert not _events_kind(
        tmp_path, "devin", blue_id, LEFTOVER_PROCESSES_EVENT
    )


def test_sweep_skipped_while_new_turn_runs(tmp_path, monkeypatch):
    broker, _index = _mk(tmp_path, process_sweep_settle_s=0)
    called = []
    monkeypatch.setattr(
        proc_sweep, "sweep_tree", lambda root, **kw: called.append(root)
    )
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="x"
        )
    )
    sess = FakeSession.instances[0]
    _attach_conn(sess, 9876)
    # A fresh turn is already in flight when the sweep lands.
    sess.status = "running"

    async def go():
        sess._fan("turn_result", {"stop_reason": "end_turn"})
        await _settle()

    run(go())
    assert called == []


def test_no_conn_means_no_sweep(tmp_path, monkeypatch):
    broker, _index = _mk(tmp_path, process_sweep_settle_s=0)
    called = []
    monkeypatch.setattr(
        proc_sweep, "sweep_tree", lambda root, **kw: called.append(root)
    )
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="x"
        )
    )
    sess = FakeSession.instances[0]
    assert getattr(sess, "conn", None) is None

    async def go():
        sess._fan("interrupted", {})
        await _settle()

    run(go())
    assert called == []


def test_empty_tree_writes_nothing(tmp_path, monkeypatch):
    broker, _index = _mk(tmp_path, process_sweep_settle_s=0)
    monkeypatch.setattr(
        proc_sweep, "sweep_tree", lambda root, **kw: []
    )
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="x"
        )
    )
    sess = FakeSession.instances[0]
    _attach_conn(sess, 9876)

    async def go():
        sess.finish()
        await _settle()

    run(go())
    assert not _events_kind(
        tmp_path, "devin", blue_id, LEFTOVER_PROCESSES_EVENT
    )


# -- per-user (last-agent-out) sweep -----------------------------------------


def _set_agent_user(broker, blue_id, user):
    broker._entries[blue_id].store._header["agent_user"] = user


def test_last_agent_out_sweeps_user(tmp_path, monkeypatch):
    broker, _index = _mk(
        tmp_path,
        process_sweep_settle_s=0,
        process_sweep_user_delay_s=0,
    )
    monkeypatch.setattr(proc_sweep, "sweep_tree", lambda root, **kw: [])
    calls = []
    monkeypatch.setattr(
        proc_sweep, "sweep_user",
        lambda user, **kw: calls.append((user, kw)) or [_leftover()],
    )
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="x"
        )
    )
    _set_agent_user(broker, blue_id, "agent-x")
    sess = FakeSession.instances[0]
    _attach_conn(sess, 9876)

    async def go():
        sess.finish()
        await _settle()

    run(go())
    assert calls and calls[0][0] == "agent-x"
    # The conn pid is excluded from the uid scan.
    assert 9876 in calls[0][1]["exclude_pids"]
    hits = _events_kind(
        tmp_path, "devin", blue_id, LEFTOVER_PROCESSES_EVENT
    )
    assert len(hits) == 1
    assert hits[0]["data"]["scope"] == "user"
    assert hits[0]["data"]["agent_user"] == "agent-x"


def test_busy_sibling_blocks_user_sweep(tmp_path, monkeypatch):
    broker, _index = _mk(
        tmp_path,
        process_sweep_settle_s=0,
        process_sweep_user_delay_s=0,
    )
    monkeypatch.setattr(proc_sweep, "sweep_tree", lambda root, **kw: [])
    called = []
    monkeypatch.setattr(
        proc_sweep, "sweep_user",
        lambda user, **kw: called.append(user),
    )
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="x"
        )
    )
    _set_agent_user(broker, blue_id, "agent-x")
    # A second live session for the same user still mid-turn
    # (auto_finish=False keeps it "running").
    other = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="y"
        )
    )
    _set_agent_user(broker, other, "agent-x")
    sess = FakeSession.instances[0]
    _attach_conn(sess, 9876)

    async def go():
        sess.finish()
        await _settle()

    run(go())
    assert called == []


def test_no_agent_user_skips_user_sweep(tmp_path, monkeypatch):
    """host-single: the broker uid is the human's — a uid-wide scan
    would flag intentional dev servers, so the sweep stays tree-only."""
    broker, _index = _mk(
        tmp_path,
        process_sweep_settle_s=0,
        process_sweep_user_delay_s=0,
    )
    monkeypatch.setattr(proc_sweep, "sweep_tree", lambda root, **kw: [])
    called = []
    monkeypatch.setattr(
        proc_sweep, "sweep_user",
        lambda user, **kw: called.append(user),
    )
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="x"
        )
    )
    sess = FakeSession.instances[0]
    _attach_conn(sess, 9876)

    async def go():
        sess.finish()
        await _settle()

    run(go())
    assert called == []
