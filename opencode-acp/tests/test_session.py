"""OpencodeSession: OpenCode mode table (build/plan via
session/set_mode), the model config select, a normalized prompt turn,
and the refused steps/fork surface."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from devin_acp.acp import AcpError
from devin_acp.session import MemoryStore, SessionConfig
from opencode_acp.session import OPENCODE_MODES, OpencodeSession


class FakeConn:
    """AcpConnection stub — records requests/notifications, no process."""

    def __init__(self):
        self.loaded_sessions: set[str] = set()
        self.requests: list[tuple[str, dict]] = []
        self.notifications: list[tuple[str, dict]] = []
        self.registered: dict[str, tuple] = {}
        self.down_cbs: list = []
        self.next_session_id = "oc-cli-sid"
        self.new_result: dict = {}
        self.fail_load = False
        self.revert_supported: bool | None = False
        self.AGENT_LABEL = "opencode acp"
        # sessionUpdate payloads streamed during the next
        # session/prompt (the real agent interleaves them).
        self.updates: list[dict] = []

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
            cb = self.registered.get(
                (params or {}).get("sessionId") or "", (None, None)
            )[0]
            for update in self.updates:
                if cb:
                    cb(
                        {
                            "sessionId": params.get("sessionId"),
                            "update": update,
                        }
                    )
            return {"stopReason": "end_turn", "usage": {"totalTokens": 7}}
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


# One loop for the whole test module — sessions keep tasks (prompt,
# permission timers) that must live and die on a single loop.
_LOOP = asyncio.new_event_loop()


def run(coro):
    return _LOOP.run_until_complete(coro)


def make_session(tmp_path, *, cli_sid=None, mode="build"):
    store = MemoryStore()
    store.create_session(
        "srv-1", permission_mode=mode, cli_session_id=cli_sid
    )
    conn = FakeConn()
    sess = OpencodeSession(
        "srv-1", store, conn,
        SessionConfig(default_cwd=str(tmp_path), permission_timeout=5.0),
    )
    return sess, conn, store


def drain(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


def test_mode_table():
    assert OPENCODE_MODES == ("build", "plan")
    assert OpencodeSession.VALID_MODES == OPENCODE_MODES


def test_build_mode_applied(tmp_path):
    """permission_mode 'build' reaches the CLI via session/set_mode
    after session/new."""
    sess, conn, _ = make_session(tmp_path, mode="build")
    run(sess.send("hi"))
    run(sess._prompt_task)
    methods = [m for m, _ in conn.requests]
    assert "session/new" in methods
    assert "session/set_mode" in methods
    _, params = next(
        r for r in conn.requests if r[0] == "session/set_mode"
    )
    assert params == {"sessionId": "oc-cli-sid", "modeId": "build"}


def test_plan_mode_applied(tmp_path):
    sess, conn, _ = make_session(tmp_path, mode="plan")
    run(sess.send("hi"))
    run(sess._prompt_task)
    _, params = next(
        r for r in conn.requests if r[0] == "session/set_mode"
    )
    assert params["modeId"] == "plan"


def test_unknown_mode_not_sent(tmp_path):
    """Modes outside OPENCODE_MODES never reach the wire."""
    sess, conn, _ = make_session(tmp_path, mode="bypass")
    run(sess.send("hi"))
    run(sess._prompt_task)
    assert "session/set_mode" not in [m for m, _ in conn.requests]


def test_prompt_turn_normalized(tmp_path):
    """One send -> user_message, turn_result with stop_reason/usage,
    status back to idle — the neutral vocabulary unchanged."""
    sess, conn, _ = make_session(tmp_path)
    q = sess.subscribe()
    run(sess.send("hello"))
    run(sess._prompt_task)
    frames = drain(q)
    kinds = [f["kind"] for f in frames]
    assert "user_message" in kinds
    assert "turn_result" in kinds
    result = next(f for f in frames if f["kind"] == "turn_result")
    assert result["data"]["stop_reason"] == "end_turn"
    assert result["data"]["usage"] == {"totalTokens": 7}
    assert sess.status == "idle"


def test_model_select_applied(tmp_path):
    """A requested model goes through session/set_config_option on the
    'model' select (same machinery devin uses)."""
    store = MemoryStore()
    store.create_session("srv-1", model="openai/gpt-5")
    conn = FakeConn()
    sess = OpencodeSession(
        "srv-1", store, conn,
        SessionConfig(default_cwd=str(tmp_path)),
    )
    run(sess.send("hi"))
    run(sess._prompt_task)
    _, params = next(
        r for r in conn.requests if r[0] == "session/set_config_option"
    )
    assert params["configId"] == "model"
    assert params["value"] == "openai/gpt-5"


def test_model_default_recorded(tmp_path):
    """session/new's configOptions carry the account default model —
    recorded via the conn's model_default like devin's."""
    store = MemoryStore()
    store.create_session("srv-1")
    conn = FakeConn()
    conn.new_result = {
        "configOptions": [
            {
                "id": "model",
                "name": "Model",
                "type": "select",
                "currentValue": "opencode/big-pickle",
                "options": [
                    {"value": "opencode/big-pickle", "name": "Big Pickle"},
                ],
            },
        ]
    }
    conn.model_default = None
    sess = OpencodeSession(
        "srv-1", store, conn, SessionConfig(default_cwd=str(tmp_path))
    )
    run(sess.send("hi"))
    run(sess._prompt_task)
    assert conn.model_default == "opencode/big-pickle"


def test_steps_and_fork_refused(tmp_path):
    """list_steps/fork_from_step are unset — the broker's
    `callable(...)` gate refuses them (OpenCode's own
    sessionCapabilities.fork anchors on message ids, not the
    cognition.ai/revert step surface)."""
    sess, _, _ = make_session(tmp_path)
    assert sess.list_steps is None
    assert sess.fork_from_step is None
    assert not callable(sess.list_steps)
    assert not callable(sess.fork_from_step)


def test_resume_via_session_load(tmp_path):
    """A bound cli_session_id re-attaches via session/load (multiplexed
    conn model — OpenCode persists its own session store)."""
    sess, conn, _ = make_session(tmp_path, cli_sid="cli-abc")
    run(sess.send("hi"))
    run(sess._prompt_task)
    _, params = next(
        r for r in conn.requests if r[0] == "session/load"
    )
    assert params["sessionId"] == "cli-abc"
    assert "session/new" not in [m for m, _ in conn.requests]


def test_update_stream_normalizes(tmp_path):
    """session/update chunks -> message_delta live + message persisted
    — the agent_message_chunk vocabulary opencode emits mid-turn."""
    sess, conn, _ = make_session(tmp_path)
    conn.updates = [
        {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "hi there"},
        }
    ]
    q = sess.subscribe()
    run(sess.send("hi"))
    run(sess._prompt_task)
    frames = drain(q)
    deltas = [f for f in frames if f["kind"] == "message_delta"]
    assert deltas and deltas[0]["data"]["text"] == "hi there"
    msgs = [f for f in frames if f["kind"] == "message"]
    assert msgs and msgs[0]["data"]["text"] == "hi there"
