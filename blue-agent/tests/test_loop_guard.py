"""LoopGuard — the no-op shell-call streak detector — in isolation and
wired through the broker's event adapter (journal record, live fanout,
scheduled interrupt)."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from blue_agent.broker import BlueBroker
from blue_agent.journal import SessionIndex
from blue_agent.loop_guard import LoopGuard, noop_command
from test_broker import FakeSession, run


def _tc(command, name="execute"):
    return {
        "tool_call_id": "t1",
        "name": name,
        "input": {"command": command},
    }


def _drive(sess, n, command="true", name="execute"):
    for _ in range(n):
        sess._fan("tool_call", _tc(command, name))


def _drive_in_loop(fn):
    """Run ``fn`` (typically ``sess._fan`` calls) inside the event loop —
    where a real backend emits its events — then yield a few ticks so a
    scheduled interrupt task can complete."""
    async def go():
        fn()
        for _ in range(50):
            await asyncio.sleep(0)

    run(go())


# -- LoopGuard unit ------------------------------------------------------


def test_noop_command_matching():
    assert noop_command(_tc("true")) == "true"
    assert noop_command(_tc("  true  ")) == "true"
    assert noop_command(_tc(":")) == ":"
    assert noop_command(_tc("exit  0")) == "exit 0"
    assert noop_command(_tc("true;")) == "true;"
    # claude backend spelling
    assert noop_command(_tc("true", name="Bash")) == "true"
    # non-shell tools and real commands are not no-ops
    assert noop_command(_tc("true", name="write_file")) is None
    assert noop_command(_tc("ls -la")) is None
    assert noop_command(_tc("true && ls")) is None
    assert noop_command({"name": "execute", "input": {}}) is None
    assert noop_command({"name": "execute"}) is None


def test_guard_trips_on_streak():
    now = [0.0]
    g = LoopGuard(max_noops=5, window_s=60, clock=lambda: now[0])
    for i in range(4):
        assert g.observe("tool_call", _tc("true")) is None
    hit = g.observe("tool_call", _tc("true"))
    assert hit is not None
    assert hit["command"] == "true"
    assert hit["count"] == 5
    assert hit["action"] == "interrupt"


def test_guard_streak_must_be_consecutive():
    g = LoopGuard(max_noops=3, window_s=60)
    g.observe("tool_call", _tc("true"))
    g.observe("tool_call", _tc("true"))
    # A different command…
    g.observe("tool_call", _tc("ls"))
    assert g.observe("tool_call", _tc("true")) is None
    assert g.observe("tool_call", _tc("true")) is None
    # …or a non-shell tool breaks the run.
    g.observe("tool_call", _tc("true", name="read_file"))
    for _ in range(2):
        assert g.observe("tool_call", _tc("true")) is None
    assert g.observe("tool_call", _tc("true")) is not None


def test_guard_window_expiry():
    now = [0.0]
    g = LoopGuard(max_noops=3, window_s=60, clock=lambda: now[0])
    g.observe("tool_call", _tc("true"))
    g.observe("tool_call", _tc("true"))
    now[0] += 120  # older than the window — streak restarts
    assert g.observe("tool_call", _tc("true")) is None
    assert g.observe("tool_call", _tc("true")) is None
    assert g.observe("tool_call", _tc("true")) is not None


def test_guard_fires_once_per_turn():
    g = LoopGuard(max_noops=5, window_s=60)
    hits = [
        g.observe("tool_call", _tc("true")) is not None for _ in range(10)
    ]
    assert sum(hits) == 1
    # A new turn re-arms the guard.
    assert g.observe("user_message", {"text": "go"}) is None
    hits = [
        g.observe("tool_call", _tc("true")) is not None for _ in range(5)
    ]
    assert sum(hits) == 1


def test_guard_resets_on_terminal():
    g = LoopGuard(max_noops=3, window_s=60)
    g.observe("tool_call", _tc("true"))
    g.observe("tool_call", _tc("true"))
    g.observe("turn_result", {})
    assert g.observe("tool_call", _tc("true")) is None
    # Terminal also re-arms after a trip.
    g.observe("tool_call", _tc("true"))
    assert g.observe("tool_call", _tc("true")) is not None
    g.observe("interrupted", {})
    assert g.fired is False


# -- broker wiring ---------------------------------------------------------


def _make(tmp_path, **kw):
    FakeSession.instances = []
    index = SessionIndex(tmp_path / "state" / "index.json")
    broker = BlueBroker(
        index=index,
        session_factories={
            "devin": lambda blue_id, store, **fkw: FakeSession(
                blue_id,
                store,
                auto_finish=False,
                adapter=fkw.get("event_adapter"),
            ),
        },
        **kw,
    )
    return broker


def test_broker_guard_records_event_and_interrupts(tmp_path):
    broker = _make(tmp_path)
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="work"
        )
    )
    sess = FakeSession.instances[0]
    q = sess.subscribe()
    _drive_in_loop(lambda: _drive(sess, 6))
    assert sess.interrupted
    events = run(broker.events(blue_id))
    kinds = [e["kind"] for e in events]
    assert kinds.count("loop_guard") == 1
    hit = next(e for e in events if e["kind"] == "loop_guard")
    assert hit["data"]["command"] == "true"
    assert hit["data"]["count"] == 5
    # Live subscribers saw the guard frame, and the interrupt landed
    # as a normal terminal frame.
    live_kinds = []
    while not q.empty():
        live_kinds.append(q.get_nowait()["kind"])
    assert "loop_guard" in live_kinds
    assert "interrupted" in kinds
    run(broker.shutdown())


def test_broker_guard_broken_streak_no_fire(tmp_path):
    broker = _make(tmp_path)
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="work"
        )
    )
    sess = FakeSession.instances[0]

    def drive():
        _drive(sess, 4)
        sess._fan("tool_call", _tc("make test"))
        _drive(sess, 4)

    _drive_in_loop(drive)
    assert not sess.interrupted
    assert "loop_guard" not in [
        e["kind"] for e in run(broker.events(blue_id))
    ]
    run(broker.shutdown())


def test_broker_guard_rearms_next_turn(tmp_path):
    broker = _make(tmp_path)
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="work"
        )
    )
    sess = FakeSession.instances[0]
    _drive_in_loop(lambda: _drive(sess, 5))
    assert sess.interrupted
    # Next turn: send a follow-up and run the streak again — the
    # user_message reset lets it fire once more.
    sess.interrupted = False
    run(broker.send(blue_id, "again"))
    _drive_in_loop(lambda: _drive(sess, 5))
    assert sess.interrupted
    events = run(broker.events(blue_id))
    assert [e["kind"] for e in events].count("loop_guard") == 2
    run(broker.shutdown())


def test_broker_guard_disabled_via_config(tmp_path):
    broker = _make(tmp_path)
    out = run(broker.update_config(loop_guard_enabled=False))
    assert out["loop_guard_enabled"] is False
    assert out["changed"] is True
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="work"
        )
    )
    sess = FakeSession.instances[0]
    _drive_in_loop(lambda: _drive(sess, 8))
    assert not sess.interrupted
    assert "loop_guard" not in [
        e["kind"] for e in run(broker.events(blue_id))
    ]
    run(broker.shutdown())


def test_broker_guard_thresholds_via_config(tmp_path):
    broker = _make(tmp_path)
    run(
        broker.update_config(
            loop_guard_max_noops=2, loop_guard_window_s=30
        )
    )
    snap = broker.config_snapshot()
    assert snap["loop_guard_max_noops"] == 2
    assert snap["loop_guard_window_s"] == 30.0
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="work"
        )
    )
    sess = FakeSession.instances[0]
    _drive_in_loop(lambda: _drive(sess, 2))
    assert sess.interrupted
    run(broker.shutdown())
