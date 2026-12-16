"""Tests for BlueBroker: session creation, journal integration, status
derivation, restart re-attach + recovery marker, permissions, and the
usage_norm adapter. Backend sessions are fakes — no CLI subprocess."""
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blue_agent.broker import (
    BlueBroker,
    BlueError,
    SessionBusyError,
    normalize_turn_result,
)
from blue_agent.journal import (
    JournalStore,
    SessionIndex,
    journal_path,
    read_events,
)


class FakeSession:
    """*-acp surface stub — writes through the real JournalStore so the
    journal sees exactly what a backend would persist."""

    instances: list["FakeSession"] = []

    def __init__(self, blue_id, store, *, auto_finish=True, adapter=None, **_):
        self.sid = blue_id
        self.store = store
        self.status = "idle"
        self.subscribers: set[asyncio.Queue] = set()
        self._pending: dict = {}
        self.sent: list[str] = []
        self.auto_finish = auto_finish
        self.adapter = adapter
        self.closed = False
        self.interrupted = False
        self.step_list: list[dict] = []
        self.fork_calls: list[int] = []
        self.fork_result: str = "cli-forked-1"
        FakeSession.instances.append(self)

    # -- pub/sub --
    def subscribe(self):
        q: asyncio.Queue = asyncio.Queue()
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q):
        self.subscribers.discard(q)

    def _fan(self, kind, data):
        frame = {"seq": 0, "kind": kind, "data": data}
        adapted = self.adapter(kind, data) if self.adapter else (kind, data)
        if adapted is None:
            return
        kind, data = adapted
        seq = self.store.add_event(self.sid, kind, data)
        frame = {"seq": seq, "kind": kind, "data": data}
        for q in self.subscribers:
            q.put_nowait(frame)

    # -- turns --
    async def send(self, text):
        if self.status == "running":
            raise RuntimeError("session is busy")
        self.sent.append(text)
        self._fan("user_message", {"text": text})
        self.status = "running"
        if self.auto_finish:
            self.finish()

    def finish(self, usage=None):
        self._fan(
            "turn_result",
            {
                "stop_reason": "end_turn",
                "text": "done",
                "usage": usage or {"inputTokens": 7, "outputTokens": 3},
            },
        )
        self.status = "idle"

    async def interrupt(self):
        self.interrupted = True
        self._fan("interrupted", {})
        self.status = "idle"

    async def respond_to_permission(self, rid, decision, message=None, option_id=None):
        self._fan(
            "permission_resolved",
            {"request_id": rid, "decision": decision},
        )
        self._pending.pop(rid, None)

    async def close(self):
        self.closed = True
        self.status = "idle"

    async def list_steps(self):
        return list(self.step_list)

    async def fork_from_step(self, target_node_id):
        self.fork_calls.append(target_node_id)
        return self.fork_result


def make_broker(tmp_path, *, auto_finish=True, agent=None):
    FakeSession.instances = []
    index = SessionIndex(tmp_path / "state" / "index.json")
    factories = {}
    if agent in (None, "devin"):
        factories["devin"] = lambda blue_id, store, **kw: FakeSession(
            blue_id, store, auto_finish=auto_finish, adapter=kw.get("event_adapter")
        )
    if agent in (None, "claude"):
        factories["claude"] = lambda blue_id, store, **kw: FakeSession(
            blue_id, store, auto_finish=auto_finish, adapter=kw.get("event_adapter")
        )
    broker = BlueBroker(index=index, session_factories=factories)
    return broker, index


_LOOP = asyncio.new_event_loop()


def run(coro):
    return _LOOP.run_until_complete(coro)


def test_create_session_devin(tmp_path):
    broker, index = make_broker(tmp_path)
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="fix the bug", name="fix-bug"
        )
    )
    assert blue_id.startswith("devin-fix-bug-")
    path = journal_path(tmp_path, "devin", blue_id)
    assert path.is_file()

    header = json.loads(path.read_text().splitlines()[0])
    assert header["agent"] == "devin"
    assert header["permission_mode"] == "bypass"  # unattended default
    assert header["cwd"] == str(tmp_path.resolve())

    sess = FakeSession.instances[0]
    assert sess.sent == ["fix the bug"]

    # Index registered for id-only lookup.
    assert index.get(blue_id)["agent"] == "devin"

    # Journal has the full turn.
    events = run(broker.events(blue_id))
    assert [e["kind"] for e in events] == ["user_message", "turn_result"]
    # turn_result went through the usage_norm adapter.
    tr = events[-1]["data"]
    assert tr["usage_norm"]["input_tokens"] == 7
    assert tr["raw"]["usage"]["inputTokens"] == 7

    st = run(broker.status(blue_id))
    assert st["state"] == "idle"
    assert st["agent"] == "devin"
    assert st["blue_id"] == blue_id
    assert st["usage"]["input_tokens"] == 7
    run(broker.shutdown())


def test_create_session_conversation(tmp_path):
    """``conversation`` binds the session to a secretary conversation —
    recorded on the journal header, the index entry, and status."""
    broker, index = make_broker(tmp_path)
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path),
            agent="devin",
            prompt="x",
            conversation="2026-01-01#003",
        )
    )
    header = json.loads(
        journal_path(tmp_path, "devin", blue_id)
        .read_text()
        .splitlines()[0]
    )
    assert header["conversation"] == "2026-01-01#003"
    assert index.get(blue_id)["conversation"] == "2026-01-01#003"
    st = run(broker.status(blue_id))
    assert st["conversation"] == "2026-01-01#003"
    run(broker.shutdown())


def test_create_session_claude_default_permissions(tmp_path):
    broker, _ = make_broker(tmp_path)
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="claude", prompt="hi")
    )
    assert blue_id.startswith("claude-session-")
    header = json.loads(
        journal_path(tmp_path, "claude", blue_id).read_text().splitlines()[0]
    )
    assert header["permission_mode"] == "bypassPermissions"
    run(broker.shutdown())


def test_permission_mode_normalization_and_validation(tmp_path):
    broker, _ = make_broker(tmp_path)
    # Alias accepted and stored in native form.
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="claude", prompt="x",
            permission={"mode": "bypass"},
        )
    )
    header = json.loads(
        journal_path(tmp_path, "claude", blue_id).read_text().splitlines()[0]
    )
    assert header["permission_mode"] == "bypassPermissions"

    with pytest.raises(BlueError):
        run(
            broker.create_session(
                cwd=str(tmp_path), agent="devin", prompt="x",
                permission={"mode": "not-a-real-mode"},
            )
        )
    # …but the alias map handles the common cross-agent spelling.
    blue_id2 = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="x",
            permission={"mode": "acceptEdits"},
        )
    )
    header2 = json.loads(
        journal_path(tmp_path, "devin", blue_id2).read_text().splitlines()[0]
    )
    assert header2["permission_mode"] == "accept-edits"
    run(broker.shutdown())


def test_plan_path_preamble_and_inline(tmp_path):
    broker, _ = make_broker(tmp_path, agent="devin")
    plan = tmp_path / "plan.md"
    plan.write_text("# Plan\nDo the thing.")

    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="execute",
            plan_path="plan.md",
        )
    )
    sent = FakeSession.instances[0].sent[0]
    assert f"Follow the plan at {plan.resolve()}" in sent
    assert sent.endswith("execute")
    header = json.loads(
        journal_path(tmp_path, "devin", blue_id).read_text().splitlines()[0]
    )
    assert header["plan_path"] == "plan.md"

    blue_id2 = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="go",
            plan_path="plan.md", inline_plan=True,
        )
    )
    sent2 = FakeSession.instances[1].sent[0]
    assert "Do the thing." in sent2
    run(broker.shutdown())


def test_status_and_events_unknown_session(tmp_path):
    broker, _ = make_broker(tmp_path)
    with pytest.raises(BlueError):
        run(broker.status("devin-nope-000000"))
    with pytest.raises(BlueError):
        run(broker.events("devin-nope-000000"))
    run(broker.shutdown())


def test_send_and_events_roundtrip(tmp_path):
    broker, _ = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="one")
    )
    run(broker.send(blue_id, "two"))
    sess = FakeSession.instances[0]
    assert sess.sent == ["one", "two"]
    events = run(broker.events(blue_id))
    kinds = [e["kind"] for e in events]
    assert kinds == ["user_message", "turn_result", "user_message", "turn_result"]
    assert run(broker.events(blue_id, since_seq=2))[0]["kind"] == "user_message"
    run(broker.shutdown())


def test_restart_reattach_and_recovery_marker(tmp_path):
    broker, index = make_broker(tmp_path, agent="devin", auto_finish=False)
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="long task")
    )
    # Turn still running (auto_finish=False) — simulate broker death by
    # abandoning entries without close, then a NEW broker on same index.
    FakeSession.instances = []
    broker2 = BlueBroker(index=index, session_factories={
        "devin": lambda blue_id, store, **kw: FakeSession(
            blue_id, store, auto_finish=True, adapter=kw.get("event_adapter")
        ),
    })

    st = run(broker2.status(blue_id))
    # status() must NOT mutate the journal — no recovery marker yet.
    kinds = [e["kind"] for e in read_events(journal_path(tmp_path, "devin", blue_id))]
    assert "interrupted" not in kinds

    # send() takes ownership → recovery marker + re-attach + new turn.
    run(broker2.send(blue_id, "are you there?"))
    kinds = [e["kind"] for e in read_events(journal_path(tmp_path, "devin", blue_id))]
    assert kinds[-3:] == ["interrupted", "user_message", "turn_result"]
    assert FakeSession.instances[0].sent == ["are you there?"]
    st = run(broker2.status(blue_id))
    assert st["state"] == "idle"
    run(broker2.shutdown())


def test_status_running_and_waiting_permission(tmp_path):
    broker, _ = make_broker(tmp_path, agent="devin", auto_finish=False)
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="work")
    )
    st = run(broker.status(blue_id))
    assert st["state"] == "running"
    assert st["pending_permission"] is False

    sess = FakeSession.instances[0]
    sess._pending["r1"] = {}
    st = run(broker.status(blue_id))
    assert st["state"] == "waiting_permission"
    assert st["pending_permission"] is True
    run(broker.shutdown())


def test_interrupt_and_permission_forwarding(tmp_path):
    broker, _ = make_broker(tmp_path, agent="devin", auto_finish=False)
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="work")
    )
    res = run(broker.interrupt(blue_id))
    assert res == {"ok": True, "interrupted": True}
    sess = FakeSession.instances[0]
    assert sess.interrupted
    st = run(broker.status(blue_id))
    assert st["state"] == "interrupted"

    # respond_permission forwards to the live session.
    sess._pending["r9"] = {}
    run(broker.respond_permission(blue_id, "r9", "allow"))
    assert "r9" not in sess._pending
    run(broker.shutdown())


def test_close_detaches_but_keeps_journal(tmp_path):
    broker, _ = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    run(broker.close(blue_id))
    assert FakeSession.instances[0].closed
    # Journal still resolvable.
    st = run(broker.status(blue_id))
    assert st["blue_id"] == blue_id
    run(broker.shutdown())


def test_list_sessions(tmp_path):
    broker, _ = make_broker(tmp_path)
    run(broker.create_session(cwd=str(tmp_path), agent="devin", prompt="a", name="one"))
    run(broker.create_session(cwd=str(tmp_path), agent="claude", prompt="b", name="two"))
    sessions = run(broker.list_sessions(str(tmp_path)))
    assert len(sessions) == 2
    agents = {s["agent"] for s in sessions}
    assert agents == {"devin", "claude"}
    run(broker.shutdown())


def test_events_window_params(tmp_path):
    broker, _ = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="one")
    )
    run(broker.send(blue_id, "two"))
    # limit → most recent frames; kinds filter; before_seq paging.
    ev = run(broker.events(blue_id, limit=2))
    assert [e["kind"] for e in ev] == ["user_message", "turn_result"]
    ev = run(broker.events(blue_id, kinds="user_message"))
    assert len(ev) == 2
    ev = run(broker.events(blue_id, before_seq=3))
    assert [e["seq"] for e in ev] == [1, 2]
    run(broker.shutdown())


def test_history_turns_and_messages(tmp_path):
    broker, _ = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="one", name="hist"
        )
    )
    run(broker.send(blue_id, "two"))

    out = run(broker.history(blue_id, view="turns", n=5))
    assert out["view"] == "turns"
    assert out["total"] == 2 and out["has_more"] is False
    assert [t["prompt"] for t in out["items"]] == ["one", "two"]
    assert all(t["outcome"] == "finished" for t in out["items"])
    # usage_norm adapter ran inside the session → tokens projected.
    assert out["items"][0]["tokens"]["input"] == 7

    msgs = run(broker.history(blue_id, view="messages", n=5))
    assert msgs["total"] == 2  # default kinds: user-facing only
    assert [i["kind"] for i in msgs["items"]] == [
        "user_message", "user_message",
    ]

    msgs_all = run(broker.history(blue_id, view="messages", n=10, kinds="all"))
    assert msgs_all["total"] == 4

    page = run(broker.history(blue_id, view="messages", kinds="all", n=2))
    assert [i["seq"] for i in page["items"]] == [3, 4]
    assert page["has_more"] is True
    assert page["oldest_seq"] == 3

    with pytest.raises(BlueError):
        run(broker.history("devin-nope-000000", view="turns"))
    with pytest.raises(BlueError):
        run(broker.history(blue_id, view="bogus"))
    run(broker.shutdown())


def _count_scans(monkeypatch):
    """Spy on JournalStore._scan_seq — each call means a full-file
    open+parse, the cost the broker's read-store cache removes."""
    scans = []
    real = JournalStore._scan_seq

    def spy(self):
        scans.append(self.path)
        return real(self)

    monkeypatch.setattr(JournalStore, "_scan_seq", spy)
    return scans


def test_store_cache_serves_detached_reads(tmp_path, monkeypatch):
    broker, index = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    run(broker.send(blue_id, "two"))
    run(broker.shutdown())  # cache dies with the broker

    # Fresh broker on the same index — cold cache, journal-only reads.
    broker2 = BlueBroker(index=index, session_factories={
        "devin": lambda blue_id, store, **kw: FakeSession(
            blue_id, store, auto_finish=True, adapter=kw.get("event_adapter")
        ),
    })
    scans = _count_scans(monkeypatch)
    run(broker2.events(blue_id))
    run(broker2.events(blue_id, since_seq=1))
    run(broker2.history(blue_id, view="messages"))
    # One journal open; every later read reuses the cached store.
    assert len(scans) == 1
    assert blue_id in broker2._store_cache
    run(broker2.shutdown())


def test_store_cache_ttl_expiry(tmp_path, monkeypatch):
    broker, _ = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    run(broker.close(blue_id))

    scans = _count_scans(monkeypatch)
    monkeypatch.setattr("blue_agent.broker.STORE_CACHE_TTL_S", 0.0)
    run(broker.events(blue_id))
    run(broker.events(blue_id))
    # TTL=0 → the opportunistic sweep evicts on every call.
    assert len(scans) == 2
    run(broker.shutdown())


def test_store_cache_live_entry_and_warm_detach(tmp_path, monkeypatch):
    broker, _ = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    run(broker.send(blue_id, "two"))

    scans = _count_scans(monkeypatch)
    # Live reads go through entry.store — no journal reopen.
    ev = run(broker.events(blue_id))
    assert [e["kind"] for e in ev] == [
        "user_message", "turn_result", "user_message", "turn_result",
    ]
    run(broker.close(blue_id))
    # The detached read hits the cache seeded with the live store —
    # which saw every append — so no reopen AND no stale tail.
    ev = run(broker.events(blue_id))
    assert len(ev) == 4
    assert len(scans) == 0
    run(broker.shutdown())


def test_store_cache_reattach_stays_current(tmp_path, monkeypatch):
    broker, _ = make_broker(tmp_path, agent="devin")
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    run(broker.close(blue_id))

    scans = _count_scans(monkeypatch)
    # Detached read hits the store seeded at attach — warm, no scan.
    ev = run(broker.events(blue_id))
    assert len(ev) == 2
    assert len(scans) == 0

    # Re-attach opens a fresh store (one scan) which _make_entry
    # reseeds into the cache; it sees the new turn's appends.
    run(broker.send(blue_id, "two"))
    run(broker.close(blue_id))
    ev = run(broker.events(blue_id))
    # All four events — a stale pre-attach store would only know 2.
    assert len(ev) == 4
    assert len(scans) == 1
    run(broker.shutdown())


def test_session_steps_and_fork(tmp_path):
    """steps() forwards the backend's step list; fork() mints a new
    journal bound to the forked CLI session with forked_from
    provenance on the header."""
    broker, index = make_broker(tmp_path)
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="devin", prompt="hi", name="sec"
        )
    )
    sess = FakeSession.instances[0]
    sess.step_list = [
        {"step_id": "s-1", "step_number": 1, "fork_target_node_id": 27}
    ]
    assert run(broker.steps(blue_id)) == sess.step_list

    out = run(broker.fork(blue_id, 27))
    new_id = out["blue_id"]
    assert out["forked_session_id"] == "cli-forked-1"
    assert out["forked_from"] == blue_id
    assert new_id != blue_id
    assert sess.fork_calls == [27]

    header = json.loads(
        journal_path(tmp_path, "devin", new_id)
        .read_text()
        .splitlines()[0]
    )
    assert header["cli_session_id"] == "cli-forked-1"
    assert header["forked_from"] == {
        "blue_id": blue_id,
        "target_node_id": 27,
        "forked_session_id": "cli-forked-1",
    }
    assert header["name"] == "sec"
    assert index.get(new_id)["cli_session_id"] == "cli-forked-1"
    # The source session's binding is untouched.
    assert index.get(blue_id)["blue_id"] == blue_id
    run(broker.shutdown())


def test_claude_fork_takes_message_uuid(tmp_path):
    """Claude sessions fork by message uuid — `target_node_id` passes
    through un-coerced (None forks the full transcript), and backend
    validation errors surface as BlueError."""
    broker, index = make_broker(tmp_path)
    blue_id = run(
        broker.create_session(
            cwd=str(tmp_path), agent="claude", prompt="hi"
        )
    )
    sess = FakeSession.instances[0]
    sess.step_list = [
        {"step_id": "m-1", "step_number": 1, "fork_target_node_id": "u-1"}
    ]
    assert run(broker.steps(blue_id)) == sess.step_list

    out = run(broker.fork(blue_id, "u-1"))
    assert sess.fork_calls == ["u-1"]
    header = json.loads(
        journal_path(tmp_path, "claude", out["blue_id"])
        .read_text()
        .splitlines()[0]
    )
    assert header["forked_from"]["target_node_id"] == "u-1"

    # No anchor -> full-transcript fork (claude-only semantic).
    run(broker.fork(blue_id, None))
    assert sess.fork_calls[-1] is None

    async def bad_target(target):
        raise ValueError("Message u-9 not found in session")

    sess.fork_from_step = bad_target
    with pytest.raises(BlueError):
        run(broker.fork(blue_id, "u-9"))
    run(broker.shutdown())


def test_fork_rejects_busy_and_unsupported(tmp_path):
    broker, index = make_broker(tmp_path)
    blue_id = run(
        broker.create_session(cwd=str(tmp_path), agent="devin", prompt="x")
    )
    sess = FakeSession.instances[0]
    sess.status = "running"
    with pytest.raises(SessionBusyError):
        run(broker.fork(blue_id, 27))
    sess.status = "idle"
    sess.fork_from_step = None  # backend without the extension
    sess.list_steps = None
    with pytest.raises(BlueError):
        run(broker.fork(blue_id, 27))
    with pytest.raises(BlueError):
        run(broker.steps(blue_id))
    with pytest.raises(BlueError):
        run(broker.fork(blue_id, "not-a-node"))
    run(broker.shutdown())


def test_normalize_turn_result_adapter():
    kind, data = normalize_turn_result(
        "turn_result",
        {"stop_reason": "end_turn", "usage": {"inputTokens": 5, "outputTokens": 2}},
    )
    assert kind == "turn_result"
    assert data["usage_norm"]["input_tokens"] == 5
    assert data["raw"] == {"usage": {"inputTokens": 5, "outputTokens": 2}}
    # Non-turn events pass through untouched.
    assert normalize_turn_result("message", {"text": "x"}) == ("message", {"text": "x"})
    # Claude-style already-normalized usage also works.
    _, d2 = normalize_turn_result(
        "turn_result",
        {"usage": {"input_tokens": 1, "cost_usd": 0.5}, "raw": {"sdk_usage": {}}},
    )
    assert d2["usage_norm"]["input_tokens"] == 1
    assert d2["usage_norm"]["cost_usd"] == 0.5
    assert d2["raw"] == {"sdk_usage": {}}
