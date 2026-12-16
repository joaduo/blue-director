"""Tests for DevinSession: update normalization into the neutral event
vocabulary, the permission broker, MemoryStore, and the event adapter."""
import asyncio
import base64
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from devin_acp.acp import AcpError
from devin_acp.session import (
    DevinSession,
    MemoryStore,
    SessionConfig,
    _text_from_content,
    _tool_result_text,
)


def make_config(tmp_path, **kwargs) -> SessionConfig:
    return SessionConfig(
        default_cwd=str(tmp_path), permission_timeout=5.0, **kwargs
    )


class FakeConn:
    """AcpConnection stub — records requests/notifications, no process."""

    def __init__(self):
        self.loaded_sessions: set[str] = set()
        self.requests: list[tuple[str, dict]] = []
        self.notifications: list[tuple[str, dict]] = []
        self.registered: dict[str, tuple] = {}
        self.down_cbs: list = []
        self.next_session_id = "test-cli-sid"
        self.new_result: dict = {}
        self.fail_load = False
        self.revert_supported: bool | None = True
        self.steps: list[dict] = []
        self.forked_session_id: str | None = "forked-cli-sid"

    async def ensure_started(self):
        return None

    async def request(self, method: str, params: dict | None = None) -> dict:
        self.requests.append((method, params or {}))
        if method == "session/load":
            if self.fail_load:
                raise AcpError(-32000, "no such session")
            return {"sessionId": (params or {}).get("sessionId")}
        if method == "session/new":
            return {"sessionId": self.next_session_id, **self.new_result}
        if method in ("session/set_mode", "session/set_config_option"):
            return {}
        if method == "session/prompt":
            return {"stopReason": "end_turn", "usage": {"totalTokens": 42}}
        if method == "_cognition.ai/revert/listSteps":
            return {"steps": self.steps}
        if method == "_cognition.ai/revert/forkFromStep":
            if self.forked_session_id is None:
                return {}
            return {"forkedSessionId": self.forked_session_id}
        return {}

    async def notify(self, method: str, params: dict | None = None) -> None:
        self.notifications.append((method, params or {}))

    def on_down(self, cb):
        self.down_cbs.append(cb)

    def off_down(self, cb):
        if cb in self.down_cbs:
            self.down_cbs.remove(cb)

    def register_session(self, cli_sid, on_update, on_request):
        self.registered[cli_sid] = (on_update, on_request)

    def unregister_session(self, cli_sid):
        self.registered.pop(cli_sid, None)


def make_session(tmp_path, *, cli_sid=None, mode="accept-edits", config=None):
    store = MemoryStore()
    store.create_session(
        "srv-1", permission_mode=mode, cli_session_id=cli_sid
    )
    conn = FakeConn()
    ds = DevinSession(
        "srv-1", store, conn, config or make_config(tmp_path)
    )
    return ds, conn, store


def collect(ds: DevinSession):
    """Subscribe a queue to the session and return it."""
    return ds.subscribe()


def queued(q: asyncio.Queue) -> list[dict]:
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


# One loop for the whole test module — DevinSession keeps tasks (prompt,
# permission timers) that must live and die on a single loop.
_LOOP = asyncio.new_event_loop()


def run(coro):
    return _LOOP.run_until_complete(coro)


def test_text_from_content():
    assert _text_from_content(None) == ""
    assert _text_from_content("hi") == "hi"
    assert _text_from_content({"text": "a"}) == "a"
    assert _text_from_content({"content": [{"text": "a"}, {"text": "b"}]}) == "a\nb"
    assert _text_from_content([{"text": "x"}, "y"]) == "x\ny"


def test_text_from_content_flattens_diff_blocks():
    """edit/write completions carry `diff` blocks ({path, oldText,
    newText}) — flattened to a readable -/+ rendering."""
    out = _text_from_content(
        [
            {
                "type": "diff",
                "path": "/p/f.py",
                "oldText": "a = 1\nb = 2",
                "newText": "a = 1\nb = 3",
            }
        ]
    )
    assert out == "diff /p/f.py\n- a = 1\n- b = 2\n+ a = 1\n+ b = 3"
    # New files (write) have no oldText.
    out = _text_from_content(
        [{"type": "diff", "path": "/p/new.py", "oldText": None, "newText": "x"}]
    )
    assert out == "diff /p/new.py\n+ x"


def test_tool_result_text_prefers_raw_output():
    """ACP `rawOutput` is the canonical unstructured-output field —
    Devin doesn't send it today, but it wins when present."""
    update = {
        "content": [{"type": "content", "content": {"type": "text", "text": "42 lines"}}],
        "rawOutput": "the real file body",
    }
    assert _tool_result_text(update) == "the real file body"
    update["rawOutput"] = {"text": "nested raw"}
    assert _tool_result_text(update) == "nested raw"


def test_tool_result_text_devin_shapes():
    """What Devin's completed tool_call_update actually carries:
    summary text blocks (read/exec) and diff blocks (edit/write)."""
    assert (
        _tool_result_text(
            {
                "content": [
                    {
                        "type": "content",
                        "content": {"type": "text", "text": "64 lines"},
                    }
                ]
            }
        )
        == "64 lines"
    )
    assert "diff /p/f.py" in _tool_result_text(
        {
            "content": [
                {
                    "type": "diff",
                    "path": "/p/f.py",
                    "oldText": "o",
                    "newText": "n",
                }
            ]
        }
    )


def test_tool_result_text_terminal_fallbacks():
    """An agent-hosted `terminal` block exposes no output — surface
    the terminalPreview meta when sent, else the exit code."""
    # Preview beats a bare exit-code summary text block.
    update = {
        "content": [
            {
                "type": "content",
                "content": {"type": "text", "text": "Exited with code 0"},
            }
        ],
        "_meta": {"cognition.ai/terminalPreview": "real tail\nof output"},
    }
    assert _tool_result_text(update) == "real tail\nof output"
    # Terminal block + exit meta only → honest exit note, not "".
    update = {
        "content": [{"type": "terminal", "terminalId": "eafa34"}],
        "_meta": {"terminal_exit": {"terminal_id": "eafa34", "exit_code": 0}},
    }
    assert _tool_result_text(update) == (
        "Exited with code 0 (terminal output not sent over ACP)"
    )
    # Nothing at all → empty string (callers hide the section).
    assert _tool_result_text({"status": "completed"}) == ""


def test_tool_result_applies_to_failed(tmp_path):
    """A failed tool_call_update goes through the same extraction —
    error text lands in content, is_error stays true."""
    ds, conn, store = make_session(tmp_path)
    run(ds._ensure_cli_session())
    q = collect(ds)
    ds.status = "running"
    on_update, _ = conn.registered["test-cli-sid"]
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc9",
                "status": "failed",
                "content": [
                    {
                        "type": "content",
                        "content": {
                            "type": "text",
                            "text": "String not found in file",
                        },
                    }
                ],
            },
        }
    )
    tr = next(e for e in queued(q) if e["kind"] == "tool_result")
    assert tr["data"]["is_error"] is True
    assert tr["data"]["status"] == "failed"
    assert tr["data"]["content"] == "String not found in file"


# -- agent-owned terminals (ACP v2 terminal_update / terminal_output_chunk) --


def b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def _terminal_update(tid="term_1", **fields):
    return {
        "sessionUpdate": "terminal_update",
        "terminalId": tid,
        **fields,
    }


def _terminal_exec_result(tcid="tc1", tid="term_1", status="completed"):
    """Completed tool_call_update whose only content is an agent-owned
    terminal reference — the shape exec results arrive in."""
    return {
        "sessionUpdate": "tool_call_update",
        "toolCallId": tcid,
        "status": status,
        "content": [{"type": "terminal", "terminalId": tid}],
    }


def _start(tmp_path):
    ds, conn, store = make_session(tmp_path)
    run(ds._ensure_cli_session())
    q = collect(ds)
    ds.status = "running"
    on_update, _ = conn.registered["test-cli-sid"]
    return ds, conn, store, q, on_update


def test_terminal_update_fills_tool_result(tmp_path):
    """terminal_update output lands in tool_result.content — decoded,
    preferred over the bare exit-code summary text."""
    ds, conn, store, q, on_update = _start(tmp_path)
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": _terminal_update(
                command="echo hola",
                output={"data": b64(b"hola\n")},
                exitStatus={"exitCode": 0, "signal": None},
            ),
        }
    )
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": _terminal_exec_result(),
        }
    )
    tr = next(e for e in queued(q) if e["kind"] == "tool_result")
    assert tr["data"]["tool_call_id"] == "tc1"
    assert tr["data"]["content"] == "hola\n"
    assert ds._terminals["term_1"]["command"] == "echo hola"
    assert ds._terminals["term_1"]["exit_code"] == 0


def test_terminal_output_chunk_appends(tmp_path):
    """terminal_output_chunk appends independently-encoded chunks to
    the terminal snapshot."""
    _, _, _, q, on_update = _start(tmp_path)
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": {
                "sessionUpdate": "terminal_output_chunk",
                "terminalId": "term_1",
                "data": b64(b"running "),
            },
        }
    )
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": {
                "sessionUpdate": "terminal_output_chunk",
                "terminalId": "term_1",
                "data": b64(b"tests\n"),
            },
        }
    )
    on_update(
        {"sessionId": "test-cli-sid", "update": _terminal_exec_result()}
    )
    tr = next(e for e in queued(q) if e["kind"] == "tool_result")
    assert tr["data"]["content"] == "running tests\n"


def test_terminal_output_truncated_with_notice(tmp_path):
    """A pty can stream megabytes — tool_result.content keeps the
    tail inside the display cap with a truncation notice."""
    _, _, _, q, on_update = _start(tmp_path)
    big = b"x" * 6000 + b"\nTAIL"
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": _terminal_update(output={"data": b64(big)}),
        }
    )
    on_update(
        {"sessionId": "test-cli-sid", "update": _terminal_exec_result()}
    )
    tr = next(e for e in queued(q) if e["kind"] == "tool_result")
    content = tr["data"]["content"]
    assert content.startswith("[… output truncated")
    assert content.endswith("TAIL")
    assert len(content) < 3200


def test_late_terminal_update_emits_supplemental_result(tmp_path):
    """ACP doesn't order terminal_update vs the completed
    tool_call_update — when the upsert loses the race, a second
    tool_result for the same tool_call_id carries the real output
    (consumers correlate by id, last wins)."""
    _, _, store, q, on_update = _start(tmp_path)
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": _terminal_exec_result(),
        }
    )
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": _terminal_update(
                output={"data": b64(b"late output\n")},
                exitStatus={"exitCode": 0},
            ),
        }
    )
    results = [e for e in queued(q) if e["kind"] == "tool_result"]
    assert len(results) == 2
    assert all(e["data"]["tool_call_id"] == "tc1" for e in results)
    assert results[0]["data"]["content"] == ""
    assert results[1]["data"]["content"] == "late output\n"
    # Both frames persisted in order.
    stored = [
        e["data"]["content"]
        for e in store.events_for("srv-1")
        if e["kind"] == "tool_result"
    ]
    assert stored == ["", "late output\n"]


def test_late_terminal_update_dedupes_identical_supplements(tmp_path):
    """Repeated upserts that don't change the display text don't
    spam extra tool_result frames."""
    _, _, _, q, on_update = _start(tmp_path)
    on_update(
        {"sessionId": "test-cli-sid", "update": _terminal_exec_result()}
    )
    for _ in range(2):
        on_update(
            {
                "sessionId": "test-cli-sid",
                "update": _terminal_update(command="echo hola"),
            }
        )
    results = [e for e in queued(q) if e["kind"] == "tool_result"]
    assert len(results) == 1


def test_terminal_exit_code_fallback(tmp_path):
    """exitStatus.exitCode fills the honest exit-code note when the
    completed update has no terminal_exit meta and output is empty."""
    _, _, _, q, on_update = _start(tmp_path)
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": _terminal_update(exitStatus={"exitCode": 2}),
        }
    )
    on_update(
        {"sessionId": "test-cli-sid", "update": _terminal_exec_result()}
    )
    tr = next(e for e in queued(q) if e["kind"] == "tool_result")
    assert tr["data"]["content"] == "Exited with code 2"


def test_terminal_output_ansi_stripped(tmp_path):
    """Color/cursor escapes are stripped — the content renders in a
    chat bubble, not a pty."""
    _, _, _, q, on_update = _start(tmp_path)
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": _terminal_update(
                output={"data": b64(b"\x1b[32mok\x1b[0m\n")}
            ),
        }
    )
    on_update(
        {"sessionId": "test-cli-sid", "update": _terminal_exec_result()}
    )
    tr = next(e for e in queued(q) if e["kind"] == "tool_result")
    assert tr["data"]["content"] == "ok\n"


# -- revert/fork extension (_cognition.ai/revert/*) ------------------------------


def test_list_steps_normalizes(tmp_path):
    """listSteps answers snake_cased step dicts — fork/revert anchors
    included; unknown fields are re-cased, not dropped."""
    ds, conn, store = make_session(tmp_path)
    conn.steps = [
        {
            "stepId": "s-1",
            "stepNumber": 1,
            "kind": "prompt",
            "summary": "do a thing",
            "userMessageId": "um-1",
            "revertTargetNodeId": 23,
            "forkTargetNodeId": 27,
            "futureField": True,
        },
        {"stepId": "s-2", "stepNumber": 2, "kind": "question",
         "questionNodeId": 40},
    ]
    steps = run(ds.list_steps())
    method, params = conn.requests[-1]
    assert method == "_cognition.ai/revert/listSteps"
    assert params == {"sessionId": "test-cli-sid"}
    assert steps[0] == {
        "step_id": "s-1",
        "step_number": 1,
        "kind": "prompt",
        "summary": "do a thing",
        "user_message_id": "um-1",
        "revert_target_node_id": 23,
        "fork_target_node_id": 27,
        "future_field": True,
    }
    assert steps[1]["question_node_id"] == 40
    assert "fork_target_node_id" not in steps[1]


def test_list_steps_requires_capability(tmp_path):
    """An agent that did not echo cognition.ai/revert fails fast."""
    ds, conn, store = make_session(tmp_path)
    conn.revert_supported = False
    with pytest.raises(AcpError):
        run(ds.list_steps())
    assert not any(
        m.startswith("_cognition.ai/") for m, _ in conn.requests
    )


def test_fork_from_step_returns_new_session_id(tmp_path):
    """forkFromStep ships {sessionId, targetNodeId} and returns the
    forkedSessionId; the bound session is untouched."""
    ds, conn, store = make_session(tmp_path)
    forked = run(ds.fork_from_step(27))
    assert forked == "forked-cli-sid"
    method, params = conn.requests[-1]
    assert method == "_cognition.ai/revert/forkFromStep"
    assert params == {"sessionId": "test-cli-sid", "targetNodeId": 27}
    assert ds._cli_sid == "test-cli-sid"


def test_fork_from_step_accepts_step_dict(tmp_path):
    """A list_steps step dict works as the fork target."""
    ds, conn, store = make_session(tmp_path)
    step = {"step_id": "s-1", "fork_target_node_id": 27}
    assert run(ds.fork_from_step(step)) == "forked-cli-sid"
    assert conn.requests[-1][1]["targetNodeId"] == 27


def test_fork_from_step_validates_target(tmp_path):
    ds, conn, store = make_session(tmp_path)
    with pytest.raises(ValueError):
        run(ds.fork_from_step({"step_id": "s-1"}))
    with pytest.raises(ValueError):
        run(ds.fork_from_step("abc"))
    assert not any(
        m.startswith("_cognition.ai/") for m, _ in conn.requests
    )


def test_fork_from_step_busy_and_empty_result(tmp_path):
    ds, conn, store = make_session(tmp_path)
    ds.status = "running"
    with pytest.raises(RuntimeError):
        run(ds.fork_from_step(27))
    ds.status = "idle"
    conn.forked_session_id = None
    with pytest.raises(AcpError):
        run(ds.fork_from_step(27))


def test_memory_store():
    store = MemoryStore()
    store.create_session("a", cwd="/x", permission_mode="ask")
    assert store.get_session("a")["cwd"] == "/x"
    assert store.get_session("missing") is None
    # set_title only fills an empty title.
    store.set_title("a", "hello")
    store.set_title("a", "other")
    assert store.get_session("a")["title"] == "hello"
    # Setters upsert — cli_session_id lands even without create_session.
    store.set_cli_session_id("b", "cli-1")
    assert store.get_session("b")["cli_session_id"] == "cli-1"
    seq = store.add_event("a", "k", {"v": 1})
    assert seq == 1
    assert store.events_for("a") == [{"seq": 1, "kind": "k", "data": {"v": 1}}]
    assert store.events_for("a", after_seq=1) == []


def test_new_session_binds_and_applies_options(tmp_path):
    store = MemoryStore()
    store.create_session(
        "srv-1", permission_mode="ask", model="devin-model-x"
    )
    conn = FakeConn()
    ds = DevinSession("srv-1", store, conn, make_config(tmp_path))
    run(ds._ensure_cli_session())
    assert ds._cli_sid == "test-cli-sid"
    methods = [m for m, _ in conn.requests]
    assert "session/new" in methods
    assert ("session/set_mode", {"sessionId": "test-cli-sid", "modeId": "ask"}) in conn.requests
    assert any(
        m == "session/set_config_option" and p.get("value") == "devin-model-x"
        for m, p in conn.requests
    )
    assert store.get_session("srv-1")["cli_session_id"] == "test-cli-sid"


def test_attach_existing_session(tmp_path):
    ds, conn, store = make_session(tmp_path, cli_sid="known-slug")
    run(ds._ensure_cli_session())
    methods = [m for m, _ in conn.requests]
    assert "session/load" in methods
    assert "session/new" not in methods
    assert ds._cli_sid == "known-slug"


def test_attach_falls_back_to_new(tmp_path):
    ds, conn, store = make_session(tmp_path, cli_sid="gone-slug")
    conn.fail_load = True
    run(ds._ensure_cli_session())
    methods = [m for m, _ in conn.requests]
    assert "session/load" in methods
    assert "session/new" in methods
    # The dead cli_session_id was replaced by the fresh one.
    assert store.get_session("srv-1")["cli_session_id"] == "test-cli-sid"


def test_update_normalization(tmp_path):
    ds, conn, store = make_session(tmp_path)
    run(ds._ensure_cli_session())
    q = collect(ds)
    ds.status = "running"
    on_update, _ = conn.registered["test-cli-sid"]

    # Message chunks → live message_delta frames.
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "Hello "},
            },
        }
    )
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "world"},
            },
        }
    )
    # A tool call flushes the text buffer into a persisted "message".
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc1",
                "kind": "execute",
                "title": "Ran echo",
                "rawInput": {"command": "echo hi"},
            },
        }
    )
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc1",
                "status": "completed",
                "content": [{"type": "content", "content": {"type": "text", "text": "hi\n"}}],
            },
        }
    )

    events = queued(q)
    kinds = [e["kind"] for e in events]
    assert kinds == [
        "message_delta",
        "message_delta",
        "message",
        "tool_call",
        "tool_result",
    ]

    deltas = [e["data"]["text"] for e in events if e["kind"] == "message_delta"]
    assert "".join(deltas) == "Hello world"
    # Live frames carry seq 0.
    assert all(e["seq"] == 0 for e in events if e["kind"] == "message_delta")

    msg = next(e["data"] for e in events if e["kind"] == "message")
    assert msg == {"role": "assistant", "text": "Hello world"}

    tc = next(e["data"] for e in events if e["kind"] == "tool_call")
    assert tc["tool_call_id"] == "tc1"
    assert tc["name"] == "execute"
    assert tc["input"] == {"command": "echo hi"}
    assert tc["title"] == "Ran echo"

    tr = next(e["data"] for e in events if e["kind"] == "tool_result")
    assert tr["tool_call_id"] == "tc1"
    assert tr["content"] == "hi\n"
    assert tr["is_error"] is False
    assert tr["status"] == "completed"

    # Persisted log: live deltas are not stored.
    stored = [e["kind"] for e in store.events_for("srv-1")]
    assert stored == ["message", "tool_call", "tool_result"]


def test_nonterminal_tool_call_update_is_live(tmp_path):
    ds, conn, store = make_session(tmp_path)
    run(ds._ensure_cli_session())
    q = collect(ds)
    ds.status = "running"
    on_update, _ = conn.registered["test-cli-sid"]
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc7",
                "status": "in_progress",
                "title": "Running tests",
            },
        }
    )
    events = queued(q)
    assert len(events) == 1
    assert events[0]["kind"] == "tool_call_update"
    assert events[0]["seq"] == 0
    assert events[0]["data"]["status"] == "in_progress"
    assert store.events_for("srv-1") == []


def test_raw_update_kinds_forwarded_live(tmp_path):
    """plan / usage_update / etc. reach subscribers under their own
    kind name with the raw ACP update payload — never persisted."""
    ds, conn, store = make_session(tmp_path)
    run(ds._ensure_cli_session())
    q = collect(ds)
    ds.status = "running"
    on_update, _ = conn.registered["test-cli-sid"]

    plan_update = {
        "sessionUpdate": "plan",
        "entries": [{"content": "step", "status": "pending"}],
    }
    on_update({"sessionId": "test-cli-sid", "update": plan_update})
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": {"sessionUpdate": "usage_update", "used": 1234},
        }
    )

    events = queued(q)
    assert [e["kind"] for e in events] == ["plan", "usage_update"]
    assert all(e["seq"] == 0 for e in events)
    assert events[0]["data"] == plan_update
    assert store.events_for("srv-1") == []


def test_updates_dropped_outside_running_turn(tmp_path):
    ds, conn, store = make_session(tmp_path)
    run(ds._ensure_cli_session())
    q = collect(ds)
    # status stays "idle" — replayed session/load updates are dropped.
    on_update, _ = conn.registered["test-cli-sid"]
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "replay"},
            },
        }
    )
    assert queued(q) == []


def test_thought_chunks(tmp_path):
    ds, conn, _ = make_session(tmp_path)
    run(ds._ensure_cli_session())
    q = collect(ds)
    ds.status = "running"
    on_update, _ = conn.registered["test-cli-sid"]
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": {
                "sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": "pondering"},
            },
        }
    )
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "answer"},
            },
        }
    )
    events = queued(q)
    thoughts = [e["data"] for e in events if e["kind"] == "thought"]
    assert thoughts == [{"text": "pondering"}]


def test_permission_flow(tmp_path):
    ds, conn, store = make_session(tmp_path)
    run(ds._ensure_cli_session())
    q = collect(ds)
    ds.status = "running"
    on_update, on_request = conn.registered["test-cli-sid"]
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc9",
                "kind": "execute",
                "rawInput": {"command": "rm -rf /tmp/x"},
            },
        }
    )
    options = [
        {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
        {
            "optionId": "allow_session",
            "name": "allow `rm` (this session)",
            "kind": "allow_always",
        },
        {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
    ]

    async def request_and_answer():
        task = asyncio.create_task(
            on_request(
                "session/request_permission",
                {
                    "sessionId": "test-cli-sid",
                    "toolCall": {"toolCallId": "tc9"},
                    "options": options,
                },
                77,
            )
        )
        await asyncio.sleep(0)
        assert len(ds._pending) == 1
        rid = next(iter(ds._pending))
        await ds.respond_to_permission(rid, "always", option_id="allow_session")
        return await task

    result = run(request_and_answer())
    assert result == {
        "outcome": {"outcome": "selected", "optionId": "allow_session"}
    }
    events = queued(q)
    req = next(e for e in events if e["kind"] == "permission_request")
    assert req["data"]["tool_name"] == "execute"
    assert req["data"]["input"] == {"command": "rm -rf /tmp/x"}
    assert len(req["data"]["options"]) == 3
    res = next(e for e in events if e["kind"] == "permission_resolved")
    assert res["data"]["decision"] == "always"
    assert res["data"]["option_name"] == "allow `rm` (this session)"


def test_permission_decision_fallback(tmp_path):
    """Without an explicit option_id the decision kind maps to an option."""
    ds, conn, _ = make_session(tmp_path)
    run(ds._ensure_cli_session())
    ds.status = "running"
    _, on_request = conn.registered["test-cli-sid"]
    options = [
        {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
        {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
    ]

    async def request_and_deny():
        task = asyncio.create_task(
            on_request(
                "session/request_permission",
                {"sessionId": "test-cli-sid", "toolCall": {}, "options": options},
                1,
            )
        )
        await asyncio.sleep(0)
        rid = next(iter(ds._pending))
        await ds.respond_to_permission(rid, "deny")
        return await task

    result = run(request_and_deny())
    assert result["outcome"]["optionId"] == "reject_once"


def test_interrupt_cancels_and_denies(tmp_path):
    ds, conn, _ = make_session(tmp_path)
    run(ds._ensure_cli_session())
    q = collect(ds)
    ds.status = "running"
    run(ds.interrupt())
    assert ("session/cancel", {"sessionId": "test-cli-sid"}) in conn.notifications
    kinds = [e["kind"] for e in queued(q)]
    assert "interrupted" in kinds
    assert ds.status == "idle"


def test_send_busy_guard(tmp_path):
    ds, conn, store = make_session(tmp_path)
    run(ds._ensure_cli_session())
    ds.status = "running"
    with pytest.raises(RuntimeError):
        run(ds.send("hi"))


def test_send_full_turn(tmp_path):
    ds, conn, store = make_session(tmp_path)
    q = collect(ds)
    run(ds.send("hello"))
    run(ds._prompt_task)
    events = queued(q)
    kinds = [e["kind"] for e in events]
    assert kinds[0] == "user_message"
    assert "status" in kinds
    assert "turn_result" in kinds
    assert ds.status == "idle"
    result = next(e["data"] for e in events if e["kind"] == "turn_result")
    assert result["stop_reason"] == "end_turn"
    assert result["usage"] == {"totalTokens": 42}
    # The prompt text landed as the session title.
    assert store.get_session("srv-1")["title"] == "hello"


def test_event_adapter_translates_and_drops(tmp_path):
    """event_adapter rewrites (kind, data) before persist+fanout;
    returning None drops the event entirely."""

    def adapter(kind, data):
        if kind == "message":
            return "assistant_text", {"content": data["text"]}
        if kind == "tool_result":
            return None
        if kind == "status":
            return "session_status", data
        return kind, data

    ds, conn, store = make_session(
        tmp_path, config=make_config(tmp_path, event_adapter=adapter)
    )
    run(ds._ensure_cli_session())
    q = collect(ds)
    ds.status = "running"
    on_update, _ = conn.registered["test-cli-sid"]
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "hi"},
            },
        }
    )
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc1",
                "kind": "execute",
                "rawInput": {},
            },
        }
    )
    on_update(
        {
            "sessionId": "test-cli-sid",
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc1",
                "status": "completed",
                "content": [{"type": "text", "text": "done"}],
            },
        }
    )

    events = queued(q)
    kinds = [e["kind"] for e in events]
    # message_delta passes through, message→assistant_text, tool_call
    # passes through, tool_result dropped.
    assert kinds == ["message_delta", "assistant_text", "tool_call"]
    adapted = next(e for e in events if e["kind"] == "assistant_text")
    assert adapted["data"] == {"content": "hi"}

    # Same translation applied to the persisted log.
    stored = [e["kind"] for e in store.events_for("srv-1")]
    assert stored == ["assistant_text", "tool_call"]

    # status frames go through the adapter too.
    ds._set_status("idle")
    status_frames = [e for e in queued(q) if e["kind"] == "session_status"]
    assert status_frames and status_frames[0]["data"] == {"status": "idle"}


# -- model selection / visibility ---------------------------------------------


class ModelStore(MemoryStore):
    """MemoryStore with blue-agent's optional model hooks."""

    def set_effective_model(self, sid, model):
        self.sessions.setdefault(sid, {})["effective_model"] = model

    def set_model(self, sid, model):
        row = self.sessions.setdefault(sid, {})
        row["model"] = model
        row["effective_model"] = None


def _model_opts(current, values=("swe-1", "gpt-x")):
    return [
        {
            "id": "model",
            "type": "select",
            "currentValue": current,
            "options": [{"value": v, "name": v.upper()} for v in values],
        }
    ]


def _model_session(tmp_path, **row):
    store = ModelStore()
    store.create_session("srv-1", permission_mode="bypass", **row)
    conn = FakeConn()
    conn.model_default = None
    ds = DevinSession("srv-1", store, conn, make_config(tmp_path))
    return ds, conn, store


def test_new_session_records_default_model(tmp_path):
    ds, conn, store = _model_session(tmp_path)
    conn.new_result = {"configOptions": _model_opts("swe-1")}
    asyncio.run(ds._ensure_cli_session())
    assert store.sessions["srv-1"]["effective_model"] == "swe-1"
    assert conn.model_default == "swe-1"
    assert not any(
        m == "session/set_config_option" for m, _ in conn.requests
    )


def test_new_session_applies_requested_model(tmp_path):
    ds, conn, store = _model_session(tmp_path, model="gpt-x")
    conn.new_result = {"configOptions": _model_opts("swe-1")}
    asyncio.run(ds._ensure_cli_session())
    sets = [p for m, p in conn.requests if m == "session/set_config_option"]
    assert sets == [
        {"sessionId": "test-cli-sid", "configId": "model", "value": "gpt-x"}
    ]
    assert store.sessions["srv-1"]["effective_model"] == "gpt-x"


def test_set_model_hot_on_attached_session(tmp_path):
    ds, conn, store = _model_session(tmp_path)
    conn.new_result = {"configOptions": _model_opts("swe-1")}

    async def go():
        await ds._ensure_cli_session()
        return await ds.set_model("gpt-x")

    assert asyncio.run(go()) == "live"
    assert store.sessions["srv-1"]["model"] == "gpt-x"
    assert store.sessions["srv-1"]["effective_model"] == "gpt-x"


def test_set_model_detached_defers_to_attach(tmp_path):
    ds, conn, store = _model_session(tmp_path, cli_session_id="old-sid")
    assert asyncio.run(ds.set_model("gpt-x")) == "reconnect"
    assert conn.requests == []
    # Next attach (session/load reporting another model) re-asserts it.
    orig = conn.request

    async def request(method, params=None):
        if method == "session/load":
            conn.requests.append((method, params or {}))
            return {"configOptions": _model_opts("swe-1")}
        return await orig(method, params)

    conn.request = request
    asyncio.run(ds._ensure_cli_session())
    sets = [p for m, p in conn.requests if m == "session/set_config_option"]
    assert sets and sets[0]["value"] == "gpt-x"


def test_config_option_update_tracks_model_when_idle(tmp_path):
    ds, conn, store = _model_session(tmp_path)
    ds._on_update(
        {
            "update": {
                "sessionUpdate": "config_option_update",
                "configOptions": _model_opts("gpt-x"),
            }
        }
    )
    assert store.sessions["srv-1"]["effective_model"] == "gpt-x"
