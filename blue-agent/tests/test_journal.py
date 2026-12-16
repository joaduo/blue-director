"""Tests for the .blue_agent journal layer: JournalStore (SessionStore
protocol over JSONL), event reads, state derivation, project listing,
and the broker-global SessionIndex."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blue_agent.journal import (
    TAIL_CACHE,
    JournalStore,
    SessionIndex,
    create_journal,
    derive_state,
    group_turns,
    journal_path,
    list_journals,
    make_blue_id,
    read_events,
    slugify,
)


def test_slugify_and_blue_id():
    assert slugify("Fix Auth Tests!!") == "fix-auth-tests"
    assert slugify(None) == "session"
    assert slugify("") == "session"
    bid = make_blue_id("devin", "My Task")
    assert bid.startswith("devin-my-task-")
    assert len(bid.rsplit("-", 1)[1]) == 6
    bid2 = make_blue_id("claude")
    assert bid2.startswith("claude-session-")


def test_create_and_open_journal(tmp_path):
    cwd = tmp_path / "proj"
    store = create_journal(
        cwd, "devin", "devin-t-abc123",
        name="t", permission={"mode": "bypass"}, model="m1",
    )
    path = journal_path(cwd, "devin", "devin-t-abc123")
    assert path == store.path
    assert path.is_file()

    header = json.loads(path.read_text().splitlines()[0])
    assert header["type"] == "header"
    assert header["blue_id"] == "devin-t-abc123"
    assert header["agent"] == "devin"
    assert header["cwd"] == str(cwd.resolve())
    assert header["permission_mode"] == "bypass"
    assert header["cli_session_id"] is None

    reopened = JournalStore.open(path)
    assert reopened is not None
    assert reopened.header["blue_id"] == "devin-t-abc123"
    assert JournalStore.open(tmp_path / "missing.jsonl") is None


def test_add_event_seq_and_read(tmp_path):
    cwd = tmp_path
    store = create_journal(cwd, "claude", "claude-x-1")
    s1 = store.add_event("claude-x-1", "user_message", {"text": "hi"})
    s2 = store.add_event("claude-x-1", "message", {"role": "assistant", "text": "yo"})
    assert (s1, s2) == (1, 2)

    # Reopen — seq continues, events readable.
    store2 = JournalStore.open(store.path)
    s3 = store2.add_event("claude-x-1", "turn_result", {"stop_reason": "end_turn"})
    assert s3 == 3

    events = read_events(store.path)
    assert [e["kind"] for e in events] == ["user_message", "message", "turn_result"]
    assert [e["seq"] for e in events] == [1, 2, 3]
    assert all("ts" in e for e in events)
    assert read_events(store.path, since_seq=1)[0]["kind"] == "message"
    assert read_events(store.path, since_seq=3) == []


def test_header_patch_preserves_events(tmp_path):
    cwd = tmp_path
    store = create_journal(cwd, "devin", "devin-p-1", name=None)
    store.add_event("devin-p-1", "user_message", {"text": "a"})
    store.set_cli_session_id("devin-p-1", "native-slug")
    store.set_title("devin-p-1", "first prompt title")
    store.set_title("devin-p-1", "ignored second")

    reopened = JournalStore.open(store.path)
    row = reopened.get_session("devin-p-1")
    assert row["cli_session_id"] == "native-slug"
    assert row["title"] == "first prompt title"
    # Events survived the header rewrite.
    assert [e["kind"] for e in reopened.events()] == ["user_message"]
    # And seq continued correctly after rewrite.
    assert reopened.add_event("devin-p-1", "k", {}) == 2


def test_derive_state(tmp_path):
    def ev(kind, rid=None):
        data = {"request_id": rid} if rid else {}
        return {"seq": 0, "kind": kind, "data": data}

    assert derive_state([]) == "unknown"
    assert derive_state([ev("user_message")]) == "interrupted"
    assert derive_state([ev("user_message"), ev("message")]) == "interrupted"
    assert derive_state([ev("user_message"), ev("turn_result")]) == "idle"
    assert derive_state([ev("user_message"), ev("interrupted")]) == "interrupted"
    assert derive_state([ev("user_message"), ev("error")]) == "error"
    assert derive_state([ev("user_message"), ev("permission_request", "r1")]) == "waiting_permission"
    # Answered permission → keep scanning → user_message → interrupted.
    assert derive_state([
        ev("user_message"), ev("permission_request", "r1"), ev("permission_resolved", "r1"),
    ]) == "interrupted"
    # Unanswered request is the tail → waiting_permission.
    assert derive_state([
        ev("user_message"), ev("permission_resolved", "r0"), ev("permission_request", "r1"),
    ]) == "waiting_permission"


def test_list_journals(tmp_path):
    cwd = tmp_path / "proj"
    create_journal(cwd, "devin", "devin-a-1", name="alpha")
    create_journal(cwd, "claude", "claude-b-2", name="beta")
    create_journal(tmp_path / "other", "devin", "devin-c-3")

    sessions = list_journals(cwd)
    ids = {s["blue_id"] for s in sessions}
    assert ids == {"devin-a-1", "claude-b-2"}
    by_id = {s["blue_id"]: s for s in sessions}
    assert by_id["devin-a-1"]["agent"] == "devin"
    assert by_id["devin-a-1"]["state"] == "unknown"
    assert "path" in by_id["devin-a-1"]
    assert list_journals(tmp_path / "nonexistent") == []


def _frame(seq, kind, **data):
    return {"seq": seq, "ts": float(seq), "kind": kind, "data": data}


def test_window_small_journal_fully_cached(tmp_path):
    store = create_journal(tmp_path, "devin", "devin-w-1")
    for i in range(1, 6):
        store.add_event("devin-w-1", "message", {"text": f"m{i}", "n": i})

    # Every query is cache-served and matches a full disk read.
    assert [e["seq"] for e in store.window()] == [1, 2, 3, 4, 5]
    assert [e["seq"] for e in store.window(limit=2)] == [4, 5]
    assert [e["seq"] for e in store.window(before_seq=4, limit=2)] == [2, 3]
    assert [e["seq"] for e in store.window(since_seq=2)] == [3, 4, 5]
    assert [
        e["seq"] for e in store.window(kinds="message")
    ] == [1, 2, 3, 4, 5]
    assert store.window(kinds="user_message") == []
    assert store.window(since_seq=5) == []
    assert store.window(before_seq=1) == []


def test_window_cache_eviction_and_disk_fallback(tmp_path):
    store = create_journal(tmp_path, "devin", "devin-w-2")
    total = TAIL_CACHE + 30
    for i in range(total):
        store.add_event("devin-w-2", "message", {"text": f"m{i}"})

    # Reopen — cache seeds from disk with only the last TAIL_CACHE.
    store = JournalStore.open(store.path)
    assert len(store._tail) == TAIL_CACHE
    assert store._tail[0]["seq"] == total - TAIL_CACHE + 1

    # "last n" inside the suffix: cache-served, correct.
    got = store.window(limit=5)
    assert [e["seq"] for e in got] == list(range(total - 4, total + 1))
    # before_seq paging inside the suffix.
    got = store.window(before_seq=total - 10, limit=3)
    assert [e["seq"] for e in got] == [total - 13, total - 12, total - 11]
    # Reaching below the cache floor falls back to disk — still correct.
    got = store.window(since_seq=0, limit=total)
    assert len(got) == total
    assert got[0]["seq"] == 1 and got[-1]["seq"] == total
    # kinds filter applies before limit (last n *matching*).;
    store.add_event("devin-w-2", "user_message", {"text": "ping"})
    got = store.window(kinds="user_message", limit=1)
    assert [e["kind"] for e in got] == ["user_message"]
    assert got[0]["seq"] == total + 1


def test_group_turns_basic_and_pseudo_turn():
    events = [
        _frame(1, "lifecycle", phase="setup", step="setup_project", rc=0),
        _frame(2, "user_message", text="fix the bug"),
        _frame(3, "tool_call", name="exec", input={}),
        _frame(4, "tool_result", content="ok", status="completed"),
        _frame(5, "message", role="assistant", text="done, fixed it"),
        _frame(6, "turn_result", stop_reason="end_turn", duration_ms=1200,
               usage={"inputTokens": 10, "outputTokens": 4}),
        _frame(7, "lifecycle", phase="teardown", step="teardown_plan", rc=0),
        _frame(8, "user_message", text="now add tests"),
        _frame(9, "message", role="assistant", text="adding"),
        # turn 2 left open (no terminal)
    ]
    turns = group_turns(events)
    assert len(turns) == 3

    setup = turns[0]
    assert setup["prompt"] is None
    assert setup["seq_start"] == 1 and setup["seq_end"] == 1
    assert setup["lifecycle"][0]["step"] == "setup_project"

    t1 = turns[1]
    assert t1["prompt"] == "fix the bug"
    assert t1["outcome"] == "finished"
    assert t1["stop_reason"] == "end_turn"
    assert t1["duration_ms"] == 1200
    assert t1["tokens"] == {"input": 10, "output": 4, "total": None}
    assert t1["tool_calls"] == 1
    assert t1["tools"] == ["exec"]
    assert t1["reply"] == "done, fixed it"
    # teardown lifecycle lands inside the same turn span.
    assert [l["phase"] for l in t1["lifecycle"]] == ["teardown"]

    t2 = turns[2]
    assert t2["prompt"] == "now add tests"
    assert t2["outcome"] == "open"
    assert t2["reply"] == "adding"


def test_group_turns_interrupted_and_usage_norm():
    events = [
        _frame(1, "user_message", text="long job"),
        _frame(2, "interrupted", reason="user"),
        _frame(3, "user_message", text="again"),
        _frame(4, "turn_result", usage_norm={
            "input_tokens": 3, "output_tokens": 1, "total_tokens": 4,
        }),
    ]
    turns = group_turns(events)
    assert [t["outcome"] for t in turns] == ["interrupted", "finished"]
    assert turns[1]["tokens"]["total"] == 4


def test_messages_view_defaults_caps_and_paging(tmp_path):
    store = create_journal(tmp_path, "devin", "devin-m-1")
    long_text = "x" * 5000
    store.add_event("devin-m-1", "user_message", {"text": "hello"})
    store.add_event("devin-m-1", "thought", {"text": "hmm"})
    store.add_event("devin-m-1", "message", {"text": long_text})
    store.add_event("devin-m-1", "tool_call", {"name": "exec", "input": {"cmd": "ls"}})
    store.add_event("devin-m-1", "tool_result", {"content": "files", "status": "completed"})

    # Default: user-facing only.
    view = store.messages_view(n=5)
    assert view["view"] == "messages"
    assert view["total"] == 2
    assert [i["kind"] for i in view["items"]] == ["user_message", "message"]
    assert view["items"][0]["role"] == "user"
    assert view["items"][1]["role"] == "assistant"
    assert view["has_more"] is False
    # max_chars caps the long message (default 1600).
    assert len(view["items"][1]["text"]) == 1601  # 1600 + ellipsis

    # Drill-down with all kinds + bigger cap.
    view = store.messages_view(n=10, kinds="all", max_chars=100)
    assert view["total"] == 5
    kinds = [i["kind"] for i in view["items"]]
    assert kinds == [
        "user_message", "thought", "message", "tool_call", "tool_result",
    ]
    tc = view["items"][3]
    assert tc["name"] == "exec"
    assert "input" not in tc  # raw input never projected
    tr = view["items"][4]
    assert tr["status"] == "completed"
    assert tr["content"] == "files"

    # Paging: n=2 pages backward via before_seq.
    view = store.messages_view(n=2, kinds="all")
    assert view["total"] == 5 and view["has_more"] is True
    assert [i["seq"] for i in view["items"]] == [4, 5]
    assert view["oldest_seq"] == 4
    view2 = store.messages_view(n=2, kinds="all", before_seq=view["oldest_seq"])
    assert [i["seq"] for i in view2["items"]] == [2, 3]
    assert view2["has_more"] is True


def test_session_index(tmp_path):
    idx = SessionIndex(tmp_path / "state" / "index.json")
    assert idx.get("nope") is None
    idx.register("devin-x-1", cwd="/p", agent="devin", path="/p/.blue_agent/devin/sessions/devin-x-1.jsonl", name="x")
    # New instance — persisted.
    idx2 = SessionIndex(tmp_path / "state" / "index.json")
    entry = idx2.get("devin-x-1")
    assert entry["cwd"] == "/p"
    assert entry["agent"] == "devin"
    path, agent = idx2.resolve("devin-x-1")
    assert str(path).endswith("devin-x-1.jsonl")
    assert agent == "devin"
    # Re-register keeps created_at.
    first = idx2.get("devin-x-1")["created_at"]
    idx2.register("devin-x-1", cwd="/p2", agent="devin", path="/other.jsonl")
    assert idx2.get("devin-x-1")["cwd"] == "/p2"
    assert idx2.get("devin-x-1")["created_at"] == first
