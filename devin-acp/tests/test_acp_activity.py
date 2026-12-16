"""AcpConnection.last_activity — stamped on every inbound frame in
_read_loop and every outbound frame in _write so the broker's idle
reaper can tell a live conn from a lingering one."""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from devin_acp.acp import AcpConnection


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _FakeStdin:
    def __init__(self):
        self.buf = b""

    def write(self, data):
        self.buf += data

    async def drain(self):
        pass


class _FakeStdout:
    """Async-iterable line source standing in for proc.stdout."""

    def __init__(self, lines=()):
        self._lines = [line.encode() for line in lines]

    def __aiter__(self):
        async def gen():
            for line in self._lines:
                yield line

        return gen()


class _FakeProc:
    def __init__(self, lines=()):
        self.returncode = None
        self.stdin = _FakeStdin()
        self.stdout = _FakeStdout(lines)
        self.stderr = _FakeStdout()

    async def wait(self):
        self.returncode = 0
        return 0


def test_last_activity_initialized():
    conn = AcpConnection("/opt/devin/bin/devin", "key")
    assert 0 < conn.last_activity <= time.monotonic()


def test_write_stamps_last_activity():
    conn = AcpConnection("/opt/devin/bin/devin", "key")
    conn.proc = _FakeProc()
    conn.last_activity = 0.0
    run(conn._write({"jsonrpc": "2.0", "id": 1, "method": "ping"}))
    assert conn.last_activity > 0
    assert b'"ping"' in conn.proc.stdin.buf


def test_read_loop_stamps_last_activity_on_frames():
    conn = AcpConnection("/opt/devin/bin/devin", "key")
    conn.last_activity = 0.0
    proc = _FakeProc(
        lines=[
            '{"jsonrpc": "2.0", "method": "session/update", "params": {}}',
            '{"jsonrpc": "2.0", "id": 7, "result": {}}',
        ]
    )
    conn.proc = proc
    run(conn._read_loop(proc))
    assert conn.last_activity > 0


def test_read_loop_eof_does_not_stamp():
    """An immediate EOF (proc exits) is not activity."""
    conn = AcpConnection("/opt/devin/bin/devin", "key")
    conn.last_activity = 0.0
    proc = _FakeProc()
    conn.proc = proc
    run(conn._read_loop(proc))
    assert conn.last_activity == 0.0
