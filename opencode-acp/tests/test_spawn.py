"""OpencodeConnection spawn argv + lifecycle — inherited AcpConnection
behavior with the opencode label and no authenticate handshake."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from devin_acp.acp import DEFAULT_ACP_WRAPPER, _current_user
from opencode_acp.acp import OpencodeConnection


def make_conn(**kwargs) -> OpencodeConnection:
    return OpencodeConnection("/opt/opencode/bin/opencode", **kwargs)


def test_spawn_argv_direct():
    conn = make_conn()
    assert conn._spawn_argv() == ["/opt/opencode/bin/opencode", "acp"]


def test_spawn_argv_self_uses_wrapper():
    conn = make_conn(run_as=_current_user())
    assert conn._spawn_argv() == [
        DEFAULT_ACP_WRAPPER, "/opt/opencode/bin/opencode", "acp"
    ]


def test_spawn_argv_other_user_uses_sudo():
    conn = make_conn(run_as="definitely-not-" + _current_user())
    assert conn._spawn_argv() == [
        "sudo", "-n", "-u", conn.run_as,
        DEFAULT_ACP_WRAPPER, "/opt/opencode/bin/opencode", "acp",
    ]


def test_check_argv_swaps_acp_for_version():
    conn = make_conn(run_as="other-user")
    argv = conn._check_argv()
    assert argv[:-1] == conn._spawn_argv()[:-1]
    assert argv[-1] == "--version"


def test_agent_label():
    conn = make_conn()
    assert conn.AGENT_LABEL == "opencode acp"


def test_errors_carry_opencode_label():
    conn = make_conn()
    err = conn._err(-32003, "boom")
    assert str(err).startswith("opencode acp error -32003")


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_authenticate_is_a_noop():
    """No `authenticate` RPC is sent after initialize — OpenCode
    authenticates out of band (`opencode auth login`)."""
    conn = make_conn()
    sent = []

    async def fake_request(method, params=None):
        sent.append(method)
        return {}

    conn.request = fake_request
    run(conn._authenticate())
    assert sent == []


def test_ensure_started_no_auth_roundtrip():
    """initialize runs without an authenticate follow-up — the whole
    post-spawn handshake is _initialize + _authenticate(noop)."""
    conn = make_conn()
    calls = []

    async def fake_request(method, params=None):
        calls.append(method)
        return {"protocolVersion": 1}

    conn.request = fake_request
    run(conn._initialize())
    run(conn._authenticate())
    assert calls == ["initialize"]
