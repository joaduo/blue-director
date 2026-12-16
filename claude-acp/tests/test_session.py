"""Tests for ClaudeSession: SDK-message normalization into the neutral
event vocabulary, the permission bridge, resume/fallback, MemoryStore,
and the event adapter. FakeClient stands in for ClaudeSDKClient — no
subprocess, no auth."""
import asyncio
import json
import os
import re
import sys
import uuid
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import claude_acp.session as session_mod
from claude_acp.session import (
    ClaudeSession,
    MemoryStore,
    SessionConfig,
    _flatten_text,
    _normalize_usage,
    _stream_delta_text,
)
from claude_agent_sdk import (
    AssistantMessage,
    PermissionResultAllow,
    PermissionResultDeny,
    PermissionUpdate,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ThinkingBlock,
    ToolPermissionContext,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk.types import PermissionRuleValue


def make_config(tmp_path, **kwargs) -> SessionConfig:
    kwargs.setdefault("permission_timeout", 5.0)
    return SessionConfig(default_cwd=str(tmp_path), **kwargs)


class FakeClient:
    """ClaudeSDKClient stub — scripted message stream, no subprocess.

    `script` is a list of segments; query() call N (0 = the send()
    prompt, N >= 1 = bridge wake-ups) stages segment N onto the receive
    queue. A segment with no ResultMessage gets one appended; queries
    beyond the script stage a bare ResultMessage, so every prompt gets
    a response. receive_messages() yields the queue then blocks on it —
    like the real SDK's open stream — so tests can inject() late
    messages (e.g. task notifications landing between turns).
    """

    def __init__(self, options, script=None, gate=None, fail_connect=False):
        self.options = options
        self.script = list(script if script is not None else [])
        self.gate = gate
        self.fail_connect = fail_connect
        self.queries: list[str] = []
        self.connected = False
        self.disconnected = False
        self.interrupt_calls = 0
        self._queue: asyncio.Queue = asyncio.Queue()

    async def connect(self):
        # fail_connect only rejects resume attempts — the fallback
        # fresh-session connect must succeed.
        if self.fail_connect and self.options.resume:
            raise RuntimeError("connect failed")
        self.connected = True

    async def query(self, prompt: str) -> None:
        self.queries.append(prompt)
        n = len(self.queries) - 1
        if n < len(self.script):
            turn = self.script[n]
            for msg in turn:
                self._queue.put_nowait(msg)
            if not any(isinstance(m, ResultMessage) for m in turn):
                self._queue.put_nowait(_result())
        else:
            self._queue.put_nowait(_result())

    def inject(self, msg) -> None:
        self._queue.put_nowait(msg)

    async def receive_messages(self):
        if self.gate is not None:
            await self.gate
        while True:
            yield await self._queue.get()

    async def receive_response(self):
        async for msg in self.receive_messages():
            yield msg
            if isinstance(msg, ResultMessage):
                return

    async def interrupt(self):
        self.interrupt_calls += 1

    async def disconnect(self):
        self.disconnected = True


def _result(**kw) -> ResultMessage:
    base = dict(
        subtype="success",
        duration_ms=123,
        duration_api_ms=100,
        is_error=False,
        num_turns=1,
        session_id="sess-1",
        stop_reason="end_turn",
        total_cost_usd=0.01,
        usage={"input_tokens": 10, "output_tokens": 5},
        result="done",
    )
    base.update(kw)
    return ResultMessage(**base)


def _init(session_id="sess-1") -> SystemMessage:
    return SystemMessage(subtype="init", data={"session_id": session_id})


def _task_started(
    task_id="t1", description="audit agent", **kw
) -> TaskStartedMessage:
    return TaskStartedMessage(
        subtype="task_started",
        data={},
        task_id=task_id,
        description=description,
        uuid=f"u-{task_id}-start",
        session_id="sess-1",
        **kw,
    )


def _task_notification(
    task_id="t1",
    status="completed",
    summary="task done",
    output_file="",
    **kw,
) -> TaskNotificationMessage:
    return TaskNotificationMessage(
        subtype="task_notification",
        data={},
        task_id=task_id,
        status=status,
        output_file=output_file,
        summary=summary,
        uuid=f"u-{task_id}-end",
        session_id="sess-1",
        **kw,
    )


def _task_updated(
    task_id="t1", status="killed", patch=None
) -> TaskUpdatedMessage:
    return TaskUpdatedMessage(
        subtype="task_updated",
        data={},
        task_id=task_id,
        patch=patch if patch is not None else {"status": status},
        status=status,
        session_id="sess-1",
        uuid=f"u-{task_id}-upd",
    )


def make_session(
    tmp_path,
    *,
    cli_sid=None,
    mode="bypassPermissions",
    config=None,
    script=None,
    gate=None,
    fail_connect=False,
    store_fields=None,
):
    store = MemoryStore()
    fields = {"permission_mode": mode, **(store_fields or {})}
    store.create_session("srv-1", cli_session_id=cli_sid, **fields)
    clients: list[FakeClient] = []

    def factory(options):
        c = FakeClient(options, script=script, gate=gate, fail_connect=fail_connect)
        clients.append(c)
        return c

    cs = ClaudeSession(
        "srv-1",
        store,
        config=config or make_config(tmp_path),
        client_factory=factory,
    )
    return cs, clients, store


def collect(cs: ClaudeSession):
    return cs.subscribe()


def queued(q: asyncio.Queue) -> list[dict]:
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


# One loop for the whole test module — ClaudeSession keeps tasks (prompt,
# permission timers) that must live and die on a single loop.
_LOOP = asyncio.new_event_loop()


def run(coro):
    return _LOOP.run_until_complete(coro)


def test_flatten_text():
    assert _flatten_text(None) == ""
    assert _flatten_text("hi") == "hi"
    assert _flatten_text([{"type": "text", "text": "a"}, {"text": "b"}]) == "a\nb"
    assert _flatten_text([{"type": "text", "text": "a", "nested": {"text": "x"}}]) == "a"


def test_stream_delta_text():
    assert _stream_delta_text({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hi"}}) == "hi"
    assert _stream_delta_text({"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "t"}}) == ""
    assert _stream_delta_text({"type": "message_start"}) == ""


def test_normalize_usage():
    assert _normalize_usage(None, None) is None
    u = _normalize_usage(
        {"input_tokens": 3, "output_tokens": 4, "cache_read_input_tokens": 5},
        0.02,
    )
    assert u == {
        "input_tokens": 3,
        "output_tokens": 4,
        "cache_read_tokens": 5,
        "cache_write_tokens": None,
        "cost_usd": 0.02,
    }


def test_memory_store():
    store = MemoryStore()
    store.create_session("a", cwd="/x", permission_mode="default")
    assert store.get_session("a")["cwd"] == "/x"
    assert store.get_session("missing") is None
    store.set_title("a", "hello")
    store.set_title("a", "other")
    assert store.get_session("a")["title"] == "hello"
    store.set_cli_session_id("b", "cli-1")
    assert store.get_session("b")["cli_session_id"] == "cli-1"
    seq = store.add_event("a", "k", {"v": 1})
    assert seq == 1
    assert store.events_for("a") == [{"seq": 1, "kind": "k", "data": {"v": 1}}]
    assert store.events_for("a", after_seq=1) == []


def test_new_session_connects_and_binds_id(tmp_path):
    script = [[_init("uuid-new"), AssistantMessage(content=[TextBlock("hi")], model="m")]]
    cs, clients, store = make_session(tmp_path, script=script)
    run(cs.send("hello"))
    run(cs._prompt_task)
    assert len(clients) == 1
    client = clients[0]
    assert client.connected
    assert client.options.resume is None
    assert client.options.cwd == str(tmp_path)
    assert client.options.permission_mode == "bypassPermissions"
    assert store.get_session("srv-1")["cli_session_id"] == "uuid-new"
    assert cs.status == "idle"


def test_resume_passes_session_id(tmp_path, monkeypatch):
    monkeypatch.setattr(session_mod, "_transcript_exists", lambda sid: True)
    script = [[_init("known-uuid")]]
    cs, clients, store = make_session(
        tmp_path, cli_sid="known-uuid", script=script
    )
    run(cs.send("again"))
    run(cs._prompt_task)
    assert clients[0].options.resume == "known-uuid"
    assert store.get_session("srv-1")["cli_session_id"] == "known-uuid"


def test_missing_transcript_starts_fresh(tmp_path):
    # Real _transcript_exists: a fake uuid has no ~/.claude transcript.
    cs, clients, store = make_session(tmp_path, cli_sid="no-such-uuid")
    run(cs.send("hi"))
    run(cs._prompt_task)
    assert clients[0].options.resume is None
    # The stale id was cleared; no init message → stays unset.
    assert store.get_session("srv-1")["cli_session_id"] is None


def test_resume_connect_failure_falls_back(tmp_path, monkeypatch):
    monkeypatch.setattr(session_mod, "_transcript_exists", lambda sid: True)
    cs, clients, store = make_session(
        tmp_path, cli_sid="bad-uuid", fail_connect=True
    )
    run(cs.send("hi"))
    run(cs._prompt_task)
    # First client failed on resume; second went fresh.
    assert len(clients) == 2
    assert clients[0].options.resume == "bad-uuid"
    assert clients[1].options.resume is None
    assert clients[1].connected


def test_message_normalization(tmp_path):
    script = [
        [
            _init(),
            StreamEvent(uuid="e1", session_id="s", event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hel"}}),
            StreamEvent(uuid="e2", session_id="s", event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": "lo"}}),
            AssistantMessage(content=[TextBlock("Hello")], model="m"),
            AssistantMessage(
                content=[
                    ToolUseBlock(id="tu1", name="Bash", input={"command": "ls"}),
                ],
                model="m",
            ),
            UserMessage(content=[ToolResultBlock(tool_use_id="tu1", content="file.txt", is_error=False)]),
            AssistantMessage(content=[ThinkingBlock(thinking="hmm", signature="sig"), TextBlock("done")], model="m"),
        ]
    ]
    cs, clients, store = make_session(tmp_path, script=script)
    q = collect(cs)
    run(cs.send("go"))
    run(cs._prompt_task)

    events = queued(q)
    kinds = [e["kind"] for e in events]
    # deltas live-only; message/tool_call/tool_result/thought persisted.
    assert kinds.count("message_delta") == 2
    assert "message" in kinds
    assert "tool_call" in kinds
    assert "tool_result" in kinds
    assert "thought" in kinds
    assert "turn_result" in kinds

    deltas = [e["data"]["text"] for e in events if e["kind"] == "message_delta"]
    assert deltas == ["Hel", "lo"]
    assert all(e["seq"] == 0 for e in events if e["kind"] == "message_delta")

    # The persisted "message" carries the complete block text once —
    # deltas must not be double-counted.
    messages = [e["data"]["text"] for e in events if e["kind"] == "message"]
    assert messages == ["Hello", "done"]

    tc = next(e["data"] for e in events if e["kind"] == "tool_call")
    assert tc["tool_call_id"] == "tu1"
    assert tc["name"] == "Bash"
    assert tc["input"] == {"command": "ls"}

    tr = next(e["data"] for e in events if e["kind"] == "tool_result")
    assert tr["tool_call_id"] == "tu1"
    assert tr["content"] == "file.txt"
    assert tr["is_error"] is False

    result = next(e["data"] for e in events if e["kind"] == "turn_result")
    assert result["stop_reason"] == "end_turn"
    assert result["usage"]["input_tokens"] == 10
    assert result["usage"]["cost_usd"] == 0.01
    assert result["raw"]["subtype"] == "success"

    stored = [e["kind"] for e in store.events_for("srv-1")]
    assert "message_delta" not in stored
    assert stored[0] == "user_message"


def test_prompt_echo_is_not_reemitted(tmp_path):
    script = [
        [
            UserMessage(content="refactor everything"),
            AssistantMessage(content=[TextBlock("ok")], model="m"),
        ]
    ]
    cs, clients, store = make_session(tmp_path, script=script)
    q = collect(cs)
    run(cs.send("refactor everything"))
    run(cs._prompt_task)
    user_msgs = [
        e for e in queued(q)
        if e["kind"] == "user_message"
    ]
    # Only the send()-emitted one — the SDK echo was suppressed.
    assert len(user_msgs) == 1
    assert user_msgs[0]["data"]["text"] == "refactor everything"


def test_system_init_binds_cli_sid(tmp_path):
    script = [[_init("uuid-from-init")]]
    cs, clients, store = make_session(tmp_path, script=script)
    run(cs.send("hi"))
    run(cs._prompt_task)
    assert cs._cli_sid == "uuid-from-init"
    assert store.get_session("srv-1")["cli_session_id"] == "uuid-from-init"


def test_interrupt_cancels_and_denies(tmp_path):
    # Gate keeps receive_response parked so interrupt lands mid-turn.
    gate = _LOOP.create_future()
    cs, clients, store = make_session(tmp_path, gate=gate)
    q = collect(cs)
    run(cs.send("hi"))
    assert cs.status == "running"
    run(cs.interrupt())
    assert cs.status == "idle"
    assert clients[0].interrupt_calls == 1
    kinds = [e["kind"] for e in queued(q)]
    assert kinds.count("interrupted") == 1
    # Let the turn drain — the cancelled flag dedupes, no turn_result.
    gate.set_result(None)
    run(cs._prompt_task)
    assert "turn_result" not in [e["kind"] for e in store.events_for("srv-1")]
    assert [e["kind"] for e in queued(q)].count("interrupted") == 0


def test_send_busy_guard(tmp_path):
    cs, clients, store = make_session(tmp_path)
    cs.status = "running"
    with pytest.raises(RuntimeError):
        run(cs.send("hi"))


def test_permission_flow_allow_always(tmp_path):
    cs, clients, store = make_session(tmp_path)
    q = collect(cs)
    cs.status = "running"

    async def go():
        task = asyncio.create_task(
            cs._can_use_tool("Bash", {"command": "rm -rf /tmp/x"}, SimpleNamespace(title="Run rm"))
        )
        await asyncio.sleep(0)
        rid = next(iter(cs._pending))
        await cs.respond_to_permission(rid, "always")
        return await task

    result = run(go())
    assert isinstance(result, PermissionResultAllow)
    assert result.updated_permissions is not None
    events = queued(q)
    req = next(e for e in events if e["kind"] == "permission_request")
    assert req["data"]["tool_name"] == "Bash"
    assert req["data"]["input"] == {"command": "rm -rf /tmp/x"}
    assert req["data"]["description"] == "Run rm"
    assert [o["kind"] for o in req["data"]["options"]] == [
        "allow_once", "allow_always", "reject_once",
    ]
    res = next(e for e in events if e["kind"] == "permission_resolved")
    assert res["data"]["decision"] == "always"


def test_permission_flow_deny(tmp_path):
    cs, clients, store = make_session(tmp_path)
    cs.status = "running"

    async def go():
        task = asyncio.create_task(
            cs._can_use_tool("Write", {"path": "/etc/x"}, SimpleNamespace(title=None))
        )
        await asyncio.sleep(0)
        rid = next(iter(cs._pending))
        await cs.respond_to_permission(rid, "deny", message="not today")
        return await task

    result = run(go())
    assert isinstance(result, PermissionResultDeny)
    assert result.message == "not today"


def test_permission_timeout_denies(tmp_path):
    cs, clients, store = make_session(
        tmp_path, config=make_config(tmp_path, permission_timeout=0.05)
    )
    cs.status = "running"

    # Nobody answers — the timer resolves deny.
    result = run(cs._can_use_tool("Bash", {}, SimpleNamespace(title=None)))
    assert isinstance(result, PermissionResultDeny)


def test_event_adapter_translates_and_drops(tmp_path):
    def adapter(kind, data):
        if kind == "message":
            return "assistant_text", {"content": data["text"]}
        if kind == "tool_result":
            return None
        if kind == "status":
            return "session_status", data
        return kind, data

    cs, clients, store = make_session(
        tmp_path,
        config=make_config(tmp_path, event_adapter=adapter),
        script=[[AssistantMessage(content=[TextBlock("hi")], model="m")]],
    )
    q = collect(cs)
    run(cs.send("yo"))
    run(cs._prompt_task)
    kinds = [e["kind"] for e in queued(q)]
    assert "assistant_text" in kinds
    assert "message" not in kinds
    stored = [e["kind"] for e in store.events_for("srv-1")]
    assert "assistant_text" in stored
    assert "message" not in stored
    cs._set_status("idle")
    assert any(e["kind"] == "session_status" for e in queued(q))


def test_close_disconnects_and_keeps_native_id(tmp_path):
    cs, clients, store = make_session(tmp_path, script=[[_init("sess-1")]])
    run(cs.send("hi"))
    run(cs._prompt_task)
    run(cs.close())
    assert clients[0].disconnected
    assert store.get_session("srv-1")["cli_session_id"] == "sess-1"
    assert cs.status == "idle"


def test_interactive_permissions_row_disables_can_use_tool(tmp_path):
    cs, clients, store = make_session(
        tmp_path, store_fields={"interactive_permissions": False}
    )
    run(cs.send("hi"))
    run(cs._prompt_task)
    assert clients[0].options.can_use_tool is None


def test_interactive_permissions_config_default(tmp_path):
    cs, clients, store = make_session(
        tmp_path,
        config=make_config(tmp_path, interactive_permissions=False),
    )
    run(cs.send("hi"))
    run(cs._prompt_task)
    assert clients[0].options.can_use_tool is None


def test_interactive_permissions_row_wins_over_config(tmp_path):
    cs, clients, store = make_session(
        tmp_path,
        store_fields={"interactive_permissions": True},
        config=make_config(tmp_path, interactive_permissions=False),
    )
    run(cs.send("hi"))
    run(cs._prompt_task)
    assert clients[0].options.can_use_tool is not None


def test_system_prompt_session_row_appends(tmp_path):
    cs, clients, store = make_session(
        tmp_path, store_fields={"system_prompt": "be terse"}
    )
    run(cs.send("hi"))
    run(cs._prompt_task)
    assert clients[0].options.system_prompt == {
        "type": "preset",
        "append": "be terse",
    }


def test_system_prompt_config_passes_through(tmp_path):
    cs, clients, store = make_session(
        tmp_path, config=make_config(tmp_path, system_prompt="cfg prompt")
    )
    run(cs.send("hi"))
    run(cs._prompt_task)
    assert clients[0].options.system_prompt == "cfg prompt"


def _suggestions_context() -> ToolPermissionContext:
    return ToolPermissionContext(
        suggestions=[
            PermissionUpdate(
                type="addRules",
                rules=[
                    PermissionRuleValue(tool_name="Bash", rule_content="git *")
                ],
                behavior="allow",
                destination="session",
            )
        ],
        decision_reason="needs git",
        tool_use_id="tu-9",
    )


def test_permission_request_carries_suggestions(tmp_path):
    cs, clients, store = make_session(tmp_path)
    q = collect(cs)
    cs.status = "running"

    async def go():
        task = asyncio.create_task(
            cs._can_use_tool("Bash", {"command": "git status"}, _suggestions_context())
        )
        await asyncio.sleep(0)
        rid = next(iter(cs._pending))
        await cs.respond_to_permission(rid, "deny")
        return await task

    run(go())
    req = next(
        e for e in queued(q) if e["kind"] == "permission_request"
    )
    data = req["data"]
    assert data["permission_suggestions"] == [
        {
            "type": "addRules",
            "destination": "session",
            "rules": [{"toolName": "Bash", "ruleContent": "git *"}],
            "behavior": "allow",
        }
    ]
    assert data["decision_reason"] == "needs git"
    assert data["tool_use_id"] == "tu-9"


def test_permission_always_forwards_suggested_rules(tmp_path):
    cs, clients, store = make_session(tmp_path)
    cs.status = "running"

    async def go():
        task = asyncio.create_task(
            cs._can_use_tool("Bash", {"command": "git status"}, _suggestions_context())
        )
        await asyncio.sleep(0)
        rid = next(iter(cs._pending))
        await cs.respond_to_permission(rid, "always")
        return await task

    result = run(go())
    assert isinstance(result, PermissionResultAllow)
    assert result.updated_permissions is not None
    rule = result.updated_permissions[0].rules[0]
    assert rule.tool_name == "Bash"
    assert rule.rule_content == "git *"


def _wait_until(pred, tries=1000):
    """Spin the loop until pred() — the prompt task must reach the
    state under test before the test body proceeds."""

    async def go():
        for _ in range(tries):
            if pred():
                return
            await asyncio.sleep(0)
        raise AssertionError("condition not reached")

    return run(go())


# -- background task wake-up ----------------------------------------------------


def test_background_tasks_hold_turn_and_wake(tmp_path):
    # ResultMessage with live tasks must NOT end the turn: the bridge
    # keeps consuming, and once every task reports terminal it injects
    # a wake-up query summarizing the completions.
    seg0 = [
        _init(),
        _task_started("t1", "audit agent one"),
        _task_started("t2", "audit agent two"),
        AssistantMessage(content=[TextBlock("spawned 2 agents")], model="m"),
        _result(),
        _task_notification(
            "t1", status="completed", summary="report A",
            output_file="/tmp/a.md",
        ),
        _task_notification("t2", status="failed", summary="agent crashed"),
    ]
    seg1 = [
        AssistantMessage(
            content=[TextBlock("consolidated report")], model="m"
        )
    ]
    cs, clients, store = make_session(tmp_path, script=[seg0, seg1])
    collect(cs)
    run(cs.send("audit"))
    run(cs._prompt_task)

    client = clients[0]
    assert len(client.queries) == 2
    wake = client.queries[1]
    assert "audit agent one" in wake and "completed" in wake
    assert "report A" in wake and "/tmp/a.md" in wake
    assert "audit agent two" in wake and "failed" in wake

    kinds = [e["kind"] for e in store.events_for("srv-1")]
    assert kinds.count("task_started") == 2
    assert kinds.count("task_notification") == 2
    assert kinds.count("task_wakeup") == 1
    # turn_result only after the post-wake ResultMessage.
    assert kinds[-1] == "turn_result"

    events = store.events_for("srv-1")
    tr = next(e["data"] for e in events if e["kind"] == "turn_result")
    assert tr["pending_tasks"] == []
    assert tr["raw"]["background_wait_timed_out"] is False
    assert "consolidated report" in tr["text"]
    # The pre-wait utterance flushes as its own message — it is not
    # merged into the post-wake reply text.
    msgs = [e["data"]["text"] for e in events if e["kind"] == "message"]
    assert msgs == ["spawned 2 agents", "consolidated report"]
    assert cs.status == "idle"


def test_task_terminal_via_task_updated_wakes(tmp_path):
    # Some tasks end with only a terminal task_updated (e.g. kills) —
    # that channel must also drain the active set and fire the wake.
    seg0 = [
        _task_started("t1", "watcher"),
        _result(),
        _task_updated("t1", status="killed"),
    ]
    seg1 = [AssistantMessage(content=[TextBlock("wrapped")], model="m")]
    cs, clients, store = make_session(tmp_path, script=[seg0, seg1])
    run(cs.send("go"))
    run(cs._prompt_task)
    assert len(clients[0].queries) == 2
    assert "killed" in clients[0].queries[1]
    kinds = [e["kind"] for e in store.events_for("srv-1")]
    assert "task_updated" in kinds
    assert "task_wakeup" in kinds
    assert kinds[-1] == "turn_result"
    assert cs.status == "idle"


def test_second_task_wave_extends_wait(tmp_path):
    # The post-wake turn may spawn new tasks: the wait repeats until a
    # ResultMessage arrives with zero active tasks.
    seg0 = [
        _task_started("t1", "agent one"),
        _result(),
        _task_notification("t1", summary="one done"),
    ]
    seg1 = [
        _task_started("t2", "agent two"),
        AssistantMessage(content=[TextBlock("wave 2")], model="m"),
        _result(),
        _task_notification("t2", summary="two done"),
    ]
    seg2 = [AssistantMessage(content=[TextBlock("final")], model="m")]
    cs, clients, store = make_session(
        tmp_path, script=[seg0, seg1, seg2]
    )
    run(cs.send("go"))
    run(cs._prompt_task)
    assert len(clients[0].queries) == 3
    kinds = [e["kind"] for e in store.events_for("srv-1")]
    assert kinds.count("task_wakeup") == 2
    assert kinds.count("turn_result") == 1
    assert cs.status == "idle"


def test_task_notification_injected_while_waiting(tmp_path):
    # The completion notice can land while the stream is otherwise
    # idle — the bridge is blocked on receive_messages(), so it still
    # sees it and wakes the model.
    cs, clients, store = make_session(
        tmp_path, script=[[_task_started("t1", "slow agent"), _result()]]
    )
    run(cs.send("go"))
    _wait_until(lambda: cs._awaiting_tasks)
    assert cs.status == "running"

    async def go():
        clients[0].inject(
            _task_notification("t1", summary="late finish")
        )
        await cs._prompt_task

    run(go())
    assert len(clients[0].queries) == 2
    assert "late finish" in clients[0].queries[1]
    kinds = [e["kind"] for e in store.events_for("srv-1")]
    assert kinds[-1] == "turn_result"
    assert cs.status == "idle"


def test_no_tasks_turn_result_immediate(tmp_path):
    # Regression: a turn with no background tasks still resolves at
    # the first ResultMessage with no extra query.
    cs, clients, store = make_session(
        tmp_path,
        script=[[AssistantMessage(content=[TextBlock("hi")], model="m")]],
    )
    run(cs.send("yo"))
    run(cs._prompt_task)
    assert len(clients[0].queries) == 1
    tr = next(
        e["data"] for e in store.events_for("srv-1")
        if e["kind"] == "turn_result"
    )
    assert tr["pending_tasks"] == []
    assert cs.status == "idle"


def test_background_task_wait_times_out(tmp_path):
    # A hung task must not hold the turn forever: after
    # max_background_wait_s the turn_result goes out anyway with the
    # unfinished tasks annotated.
    cs, clients, store = make_session(
        tmp_path,
        config=make_config(tmp_path, max_background_wait_s=0.05),
        script=[[_task_started("t-hung", "hung agent"), _result()]],
    )
    run(cs.send("go"))
    run(cs._prompt_task)
    assert len(clients[0].queries) == 1  # never woken
    tr = next(
        e["data"] for e in store.events_for("srv-1")
        if e["kind"] == "turn_result"
    )
    assert tr["raw"]["background_wait_timed_out"] is True
    assert [t["task_id"] for t in tr["pending_tasks"]] == ["t-hung"]
    assert cs.status == "idle"


def test_interrupt_during_task_wait(tmp_path):
    # interrupt() must end the wait immediately — the receive loop is
    # parked on an empty stream the SDK interrupt cannot unblock.
    cs, clients, store = make_session(
        tmp_path,
        config=make_config(tmp_path, max_background_wait_s=60.0),
        script=[[_task_started("t1"), _result()]],
    )
    collect(cs)
    run(cs.send("go"))
    _wait_until(lambda: cs._awaiting_tasks)
    assert cs.status == "running"

    async def go():
        await cs.interrupt()
        await cs._prompt_task

    run(go())
    assert cs.status == "idle"
    assert clients[0].interrupt_calls == 1
    assert len(clients[0].queries) == 1  # no wake prompt sent
    kinds = [e["kind"] for e in store.events_for("srv-1")]
    assert kinds.count("interrupted") == 1
    assert "turn_result" not in kinds


def test_close_during_task_wait(tmp_path):
    cs, clients, store = make_session(
        tmp_path,
        config=make_config(tmp_path, max_background_wait_s=60.0),
        script=[[_task_started("t1"), _result()]],
    )
    run(cs.send("go"))
    _wait_until(lambda: cs._awaiting_tasks)
    run(cs.close())
    assert clients[0].disconnected
    assert cs.status == "idle"


# -- model selection / visibility ---------------------------------------------


class _ModelStore(MemoryStore):
    def set_effective_model(self, sid, model):
        self.sessions.setdefault(sid, {})["effective_model"] = model

    def set_model(self, sid, model):
        row = self.sessions.setdefault(sid, {})
        row["model"] = model
        row["effective_model"] = None


def test_init_message_records_effective_model(tmp_path):
    cs, clients, _ = make_session(
        tmp_path,
        script=[[SystemMessage(
            subtype="init",
            data={"session_id": "sess-1", "model": "claude-opus-x"},
        )]],
    )
    store = _ModelStore()
    store.sessions = cs.store.sessions
    cs.store = store
    run(cs.send("hi"))
    run(cs._prompt_task)
    assert store.sessions["srv-1"]["effective_model"] == "claude-opus-x"
    # No model requested -> the CLI default (options.model unset).
    assert clients[0].options.model is None


def test_set_model_reconnects_with_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(session_mod, "_transcript_exists", lambda sid: True)
    cs, clients, store = make_session(
        tmp_path, script=[[_init("sess-1")]],
        store_fields={"model": "opus"},
    )
    run(cs.send("first"))
    run(cs._prompt_task)
    assert clients[0].options.model == "opus"
    assert run(cs.set_model("sonnet")) == "reconnect"
    assert clients[0].disconnected
    assert store.sessions["srv-1"]["model"] == "sonnet"
    run(cs.send("second"))
    run(cs._prompt_task)
    assert len(clients) == 2
    assert clients[1].options.model == "sonnet"
    assert clients[1].options.resume == "sess-1"
    # The conversation continues — only the new prompt is sent.
    assert clients[1].queries == ["second"]


def test_set_model_refused_mid_turn(tmp_path):
    cs, clients, _ = make_session(tmp_path, gate=_LOOP.create_future())
    run(cs.send("hi"))
    assert cs.status == "running"
    with pytest.raises(RuntimeError):
        run(cs.set_model("sonnet"))
    assert not clients[0].disconnected
    run(cs.close())


# -- transcript fork ---------------------------------------------------------------
_FORK_CWD = "/tmp/claude-fork-test"


def _transcript_entry(uid, parent, type_, sid, content):
    message = {"role": type_, "content": content}
    return {
        "type": type_,
        "uuid": uid,
        "parentUuid": parent,
        "sessionId": sid,
        "timestamp": "2026-01-01T00:00:00.000Z",
        "isSidechain": False,
        "message": message,
    }


def _write_transcript(tmp_path, monkeypatch, sid):
    """A minimal CLI transcript where the SDK's directory resolution
    expects it — `<CLAUDE_CONFIG_DIR>/projects/<cwd-slug>/<sid>.jsonl`
    with the config dir redirected into tmp_path. Returns the session
    cwd + project dir."""
    config_dir = tmp_path / "claude-cfg"
    slug = re.sub(r"[^a-zA-Z0-9]", "-", os.path.realpath(_FORK_CWD))
    proj_dir = config_dir / "projects" / slug
    proj_dir.mkdir(parents=True)
    u1, a1, u2, a2 = [str(uuid.uuid4()) for _ in range(4)]
    entries = [
        _transcript_entry(u1, None, "user", sid, "first prompt"),
        _transcript_entry(
            a1, u1, "assistant", sid,
            [{"type": "text", "text": "first reply"}],
        ),
        _transcript_entry(u2, a1, "user", sid, "second prompt"),
        _transcript_entry(
            a2, u2, "assistant", sid,
            [{"type": "text", "text": "second reply"}],
        ),
    ]
    (proj_dir / f"{sid}.jsonl").write_text(
        "\n".join(json.dumps(e) for e in entries) + "\n"
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    return proj_dir, [u1, a1, u2, a2]


def _transcript_messages(proj_dir, sid):
    lines = (proj_dir / f"{sid}.jsonl").read_text().splitlines()
    return [
        json.loads(l)
        for l in lines
        if json.loads(l).get("type") in ("user", "assistant")
    ]


def test_list_steps_and_full_fork(tmp_path, monkeypatch):
    sid = str(uuid.uuid4())
    proj_dir, (u1, a1, u2, a2) = _write_transcript(
        tmp_path, monkeypatch, sid
    )
    cs, _, store = make_session(
        tmp_path, cli_sid=sid, store_fields={"cwd": _FORK_CWD}
    )

    steps = run(cs.list_steps())
    assert len(steps) == 4
    assert [s["kind"] for s in steps] == [
        "user", "assistant", "user", "assistant",
    ]
    assert steps[0]["step_id"] == u1
    assert steps[0]["step_number"] == 1
    assert steps[0]["summary"] == "first prompt"
    assert steps[1]["summary"] == "first reply"
    # The fork anchor is the message uuid — fed back to fork_from_step.
    assert steps[1]["fork_target_node_id"] == a1

    forked = run(cs.fork_from_step(None))
    assert forked != sid
    msgs = _transcript_messages(proj_dir, forked)
    assert len(msgs) == 4
    assert all(e["sessionId"] == forked for e in msgs)
    # Fresh uuids with the parent chain remapped, and the source
    # recorded in forkedFrom.
    assert u1 not in {e["uuid"] for e in msgs}
    assert msgs[1]["parentUuid"] == msgs[0]["uuid"]
    assert msgs[0]["forkedFrom"]["sessionId"] == sid
    # The source session keeps its own binding.
    assert store.sessions["srv-1"]["cli_session_id"] == sid


def test_fork_slices_up_to_message(tmp_path, monkeypatch):
    sid = str(uuid.uuid4())
    proj_dir, (u1, a1, u2, a2) = _write_transcript(
        tmp_path, monkeypatch, sid
    )
    cs, _, _ = make_session(
        tmp_path, cli_sid=sid, store_fields={"cwd": _FORK_CWD}
    )

    # up_to_message_id slices the transcript inclusive — forking at
    # the first assistant reply keeps prompt+reply only.
    forked = run(cs.fork_from_step(a1))
    msgs = _transcript_messages(proj_dir, forked)
    assert [e["type"] for e in msgs] == ["user", "assistant"]
    assert msgs[-1]["forkedFrom"]["messageUuid"] == a1

    # A list_steps step dict is accepted as the target too.
    steps = run(cs.list_steps())
    forked2 = run(cs.fork_from_step(steps[0]))
    msgs2 = _transcript_messages(proj_dir, forked2)
    assert [e["type"] for e in msgs2] == ["user"]


def test_fork_target_validation(tmp_path, monkeypatch):
    sid = str(uuid.uuid4())
    proj_dir, (u1, a1, u2, a2) = _write_transcript(
        tmp_path, monkeypatch, sid
    )
    cs, _, _ = make_session(
        tmp_path, cli_sid=sid, store_fields={"cwd": _FORK_CWD}
    )
    # Non-string/dict anchors are rejected before touching disk.
    with pytest.raises(ValueError):
        run(cs.fork_from_step(27))
    # Malformed + unknown uuids surface the SDK's own errors.
    with pytest.raises(ValueError):
        run(cs.fork_from_step("not-a-uuid"))
    with pytest.raises(ValueError):
        run(cs.fork_from_step(str(uuid.uuid4())))
    assert not list(proj_dir.glob("*.jsonl"))[1:]  # nothing forked


def test_fork_requires_transcript_and_idle(tmp_path, monkeypatch):
    cs, _, _ = make_session(tmp_path)
    # Nothing persisted yet — no cli_session_id, no transcript file.
    assert run(cs.list_steps()) == []
    with pytest.raises(FileNotFoundError):
        run(cs.fork_from_step(None))

    sid = str(uuid.uuid4())
    _write_transcript(tmp_path, monkeypatch, sid)
    cs, _, _ = make_session(
        tmp_path, cli_sid=sid, store_fields={"cwd": _FORK_CWD}
    )
    cs.status = "running"
    with pytest.raises(RuntimeError):
        run(cs.fork_from_step(None))
