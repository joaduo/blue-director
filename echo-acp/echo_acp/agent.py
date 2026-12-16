"""Deterministic ACP (Agent Client Protocol) agent for tests.

Speaks newline-delimited JSON-RPC over stdio — the subset of ACP that
``devin-acp``'s ``DevinSession`` calls:

- ``initialize`` / ``authenticate`` — version negotiation, no-op auth.
- ``session/new`` / ``session/load`` — session ids; load accepts the
  given id so ``DevinSession``'s re-attach path works.
- ``session/prompt`` — resolves a reply (see ``_reply``), streams it
  as ``session/update`` ``agent_message_chunk`` notifications, then
  answers ``{stopReason, usage}``.
- ``session/cancel`` (notification) — the in-flight prompt returns
  ``{stopReason: "cancelled"}``.
- ``session/set_mode`` / ``session/set_config_option`` /
  ``session/delete`` — accepted no-ops so model/mode plumbing works.

Reply resolution (``_reply``): ``!sleep N <text>``, ``!fail <text>``,
``!reply <text>``, the ``ECHO_ACP_SCRIPT`` JSON script
(``{"map": {...}, "queue": [...]}``, re-read on mtime change), then a
verbatim echo.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from typing import Any, Optional

#: `!sleep N` hook — matches the records-era echo backend's cap.
SLEEP_CAP_S = 30.0
#: Reply stream granularity — small enough that delta plumbing is
#: exercised on short replies.
CHUNK = 40

PROTOCOL_VERSION = 2
MIN_PROTOCOL_VERSION = 1

#: Ends the secretary's resume-transcript prefix (`[System note: ...
#: transcript ...] <text>`).
_RESUME_NOTE_END = "Reply only to what follows.]\n"
#: Starts the secretary's trailing notes (`\n\n[System note: ...]`,
#: e.g. the default-title reminder).
_TRAILING_NOTE = "\n\n[System note:"


def _unwrap(text: str) -> str:
    """The secretary wraps prompts for the agent — a resume
    transcript prefix and a trailing system-note block. The
    records-era echo backend replied to the user's text; strip the
    wrappers so directives and scripted replies keep working."""
    text = text.split(_RESUME_NOTE_END, 1)[-1]
    head, sep, _ = text.rpartition(_TRAILING_NOTE)
    return head if sep else text


def _script_path() -> Optional[str]:
    p = os.environ.get("ECHO_ACP_SCRIPT")
    return p or None


class _Script:
    """File-driven reply program: exact-match ``map`` first, then a
    FIFO ``queue`` drained one reply per prompt. Reloaded whenever the
    file's mtime changes."""

    def __init__(self) -> None:
        self._mtime: Optional[float] = None
        self.map: dict[str, str] = {}
        self.queue: list[str] = []

    def resolve(self, text: str) -> Optional[str]:
        path = _script_path()
        if not path:
            return None
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return None
        if mtime != self._mtime:
            try:
                with open(path) as f:
                    doc = json.load(f)
            except (OSError, json.JSONDecodeError):
                return None
            self._mtime = mtime
            self.map = {
                str(k): str(v)
                for k, v in (doc.get("map") or {}).items()
            }
            self.queue = [str(v) for v in (doc.get("queue") or [])]
        if text in self.map:
            return self.map[text]
        if self.queue:
            return self.queue.pop(0)
        return None


class _Session:
    def __init__(self, sid: str) -> None:
        self.id = sid
        self.cancel = asyncio.Event()


class Agent:
    """The stdio ACP server — one reader loop; each request runs as a
    task so ``session/cancel`` lands while a prompt is in flight."""

    def __init__(self) -> None:
        self.sessions: dict[str, _Session] = {}
        self.script = _Script()
        self._write_lock = asyncio.Lock()

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
        await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), sys.stdin
        )
        w_transport, w_protocol = await loop.connect_write_pipe(
            asyncio.streams.FlowControlMixin, sys.stdout
        )
        self._writer = asyncio.StreamWriter(
            w_transport, w_protocol, reader, loop
        )
        tasks: set[asyncio.Task] = set()
        while True:
            line = await reader.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            task = asyncio.create_task(self._handle(msg))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        for t in tasks:
            t.cancel()

    # -- wire ----------------------------------------------------------------

    async def _send(self, frame: dict) -> None:
        data = json.dumps(frame).encode() + b"\n"
        async with self._write_lock:
            self._writer.write(data)
            await self._writer.drain()

    async def _respond(self, rid: Any, result: Any = None, error=None) -> None:
        frame: dict[str, Any] = {"jsonrpc": "2.0", "id": rid}
        if error is not None:
            frame["error"] = error
        else:
            frame["result"] = result if result is not None else {}
        await self._send(frame)

    async def _notify(self, method: str, params: dict) -> None:
        await self._send(
            {"jsonrpc": "2.0", "method": method, "params": params}
        )

    async def _chunk(self, sid: str, text: str) -> None:
        await self._notify(
            "session/update",
            {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": text},
                },
            },
        )

    # -- dispatch --------------------------------------------------------------

    async def _handle(self, msg: dict) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        rid = msg.get("id")
        if rid is None:
            # Notification — the only one we act on is session/cancel.
            if method == "session/cancel":
                sess = self.sessions.get(str(params.get("sessionId")))
                if sess is not None:
                    sess.cancel.set()
            return
        try:
            result = await self._call(method, params)
        except _Fail as e:
            await self._respond(
                rid, error={"code": -32000, "message": str(e)}
            )
            return
        except Exception as e:  # unknown method / bad params
            await self._respond(
                rid, error={"code": -32601, "message": str(e)}
            )
            return
        await self._respond(rid, result=result)

    async def _call(self, method: str, params: dict) -> Any:
        if method == "initialize":
            offered = params.get("protocolVersion") or MIN_PROTOCOL_VERSION
            return {
                "protocolVersion": min(offered, PROTOCOL_VERSION),
                "agentCapabilities": {"loadSession": True},
                "agentInfo": {"name": "echo-acp", "version": "0.1.0"},
            }
        if method == "authenticate":
            return {}
        if method == "session/new":
            sid = f"echo-{uuid.uuid4().hex[:12]}"
            self.sessions[sid] = _Session(sid)
            return {"sessionId": sid}
        if method == "session/load":
            sid = str(params.get("sessionId") or "")
            self.sessions.setdefault(sid, _Session(sid))
            return {"sessionId": sid}
        if method == "session/delete":
            self.sessions.pop(str(params.get("sessionId") or ""), None)
            return {}
        if method == "session/set_mode":
            return {}
        if method == "session/set_config_option":
            return {"configOptions": []}
        if method == "session/prompt":
            return await self._prompt(params)
        raise ValueError(f"unknown method {method!r}")

    # -- turns -----------------------------------------------------------------

    async def _prompt(self, params: dict) -> dict:
        sid = str(params.get("sessionId") or "")
        sess = self.sessions.get(sid) or _Session(sid)
        self.sessions[sid] = sess
        sess.cancel.clear()
        text = "".join(
            str(p.get("text") or "")
            for p in (params.get("prompt") or [])
            if isinstance(p, dict) and p.get("type") == "text"
        )
        try:
            reply = await self._reply(sess, text)
        except _Fail:
            raise
        except _Cancelled:
            return {"stopReason": "cancelled"}
        for i in range(0, len(reply), CHUNK):
            if sess.cancel.is_set():
                return {"stopReason": "cancelled"}
            await self._chunk(sid, reply[i : i + CHUNK])
            await asyncio.sleep(0)
        return {
            "stopReason": "end_turn",
            "usage": {
                "inputTokens": len(text),
                "outputTokens": len(reply),
                "totalTokens": len(text) + len(reply),
            },
        }

    async def _reply(self, sess: _Session, text: str) -> str:
        text = _unwrap(text or "")
        stripped = text.strip()
        if stripped.startswith("!fail"):
            raise _Fail(stripped[5:].strip() or "echo-acp: injected fault")
        if stripped.startswith("!sleep"):
            rest = stripped[6:].strip()
            num, _, tail = rest.partition(" ")
            try:
                delay = min(float(num), SLEEP_CAP_S)
            except ValueError:
                delay = 0.0
            while delay > 0:
                if sess.cancel.is_set():
                    raise _Cancelled
                step = min(delay, 0.05)
                await asyncio.sleep(step)
                delay -= step
            stripped = tail.strip() or stripped
            text = stripped  # the `!sleep` prefix is consumed
        if stripped.startswith("!reply"):
            return stripped[6:].lstrip()
        scripted = self.script.resolve(stripped)
        if scripted is not None:
            return scripted
        return text  # verbatim echo of the unwrapped user text


class _Fail(Exception):
    """`!fail <msg>` — the prompt call errors out."""


class _Cancelled(Exception):
    """Internal: prompt observed session/cancel."""


def main() -> None:
    if "--version" in sys.argv:
        print("echo-acp 0.1.0")
        return
    # Spawned as `echo-acp acp` by devin-acp's AcpConnection — the
    # subcommand is accepted and ignored; stdio is the whole interface.
    try:
        asyncio.run(Agent().run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
