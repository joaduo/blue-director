"""Tests for AcpConnection spawn argv: direct vs wrapper vs sudo -u."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from devin_acp.acp import (
    DEFAULT_ACP_WRAPPER,
    AcpConnection,
    AcpError,
    _current_user,
)


def make_conn(**kwargs) -> AcpConnection:
    return AcpConnection("/opt/devin/bin/devin", "key", **kwargs)


def test_spawn_argv_direct_without_run_as():
    conn = make_conn()
    assert conn._spawn_argv() == ["/opt/devin/bin/devin", "acp"]


def test_spawn_argv_self_uses_wrapper_without_sudo():
    conn = make_conn(run_as=_current_user())
    assert conn._spawn_argv() == [
        DEFAULT_ACP_WRAPPER, "/opt/devin/bin/devin", "acp"
    ]


def test_spawn_argv_other_user_uses_sudo():
    conn = make_conn(run_as="definitely-not-" + _current_user())
    argv = conn._spawn_argv()
    assert argv == [
        "sudo", "-n", "-u", conn.run_as,
        DEFAULT_ACP_WRAPPER, "/opt/devin/bin/devin", "acp",
    ]


def test_spawn_argv_docker_root_is_self(monkeypatch):
    """euid 0 under BLUE_AGENT_DOCKER: the share maps the workspace
    to uid 0 — run_as counts as self even though the name differs."""
    import devin_acp.acp as acp
    monkeypatch.setenv("BLUE_AGENT_DOCKER", "1")
    monkeypatch.setattr(acp.os, "geteuid", lambda: 0)
    conn = make_conn(run_as="secretary-dev")
    assert conn._spawn_argv() == [
        DEFAULT_ACP_WRAPPER, "/opt/devin/bin/devin", "acp"
    ]
    assert conn._runas_cwd() is None


def test_spawn_argv_docker_nonroot_stays_sudo(monkeypatch):
    """BLUE_AGENT_DOCKER without euid 0 keeps the sudo path — the
    agent user then holds the mount's real uid."""
    import devin_acp.acp as acp
    monkeypatch.setenv("BLUE_AGENT_DOCKER", "1")
    monkeypatch.setattr(acp.os, "geteuid", lambda: 501)
    conn = make_conn(run_as="other-user")
    assert conn._spawn_argv()[0] == "sudo"


def test_check_argv_swaps_acp_for_version():
    conn = make_conn(run_as="other-user")
    argv = conn._check_argv()
    assert argv[:-1] == conn._spawn_argv()[:-1]
    assert argv[-1] == "--version"


def test_custom_wrapper_path():
    conn = make_conn(run_as=_current_user(), acp_wrapper="/tmp/my-wrapper")
    assert conn._spawn_argv()[0] == "/tmp/my-wrapper"


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_spawn_check_noop_without_run_as():
    conn = make_conn()
    run(conn._spawn_check())  # must not raise or spawn anything


def test_spawn_check_missing_wrapper_fails_fast(tmp_path):
    conn = make_conn(
        run_as="other-user", acp_wrapper=str(tmp_path / "nope")
    )
    with pytest.raises(AcpError) as ei:
        run(conn._spawn_check())
    assert ei.value.code == -32004
    assert "wrapper" in ei.value.message.lower()


def _stub_spawn_capture(monkeypatch, seen):
    """Capture `env` passed to create_subprocess_exec while stubbing
    everything downstream of the spawn (reader loop, initialize,
    authenticate)."""
    from devin_acp import acp as acp_mod

    async def fake_exec(*argv, **kwargs):
        seen["argv"] = argv
        seen["env"] = kwargs.get("env")
        proc = type(
            "P",
            (),
            {
                "returncode": None,
                "stdin": None,
                "stdout": None,
                "stderr": None,
            },
        )()
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(
        AcpConnection, "_spawn_check", lambda self: asyncio.sleep(0)
    )
    monkeypatch.setattr(
        AcpConnection, "_initialize", lambda self: asyncio.sleep(0)
    )
    monkeypatch.setattr(
        AcpConnection, "request", lambda self, m, p: asyncio.sleep(0)
    )
    monkeypatch.setattr(
        AcpConnection, "_read_loop", lambda self, p: asyncio.sleep(0)
    )
    monkeypatch.setattr(
        AcpConnection, "_drain_stderr", lambda self, p: asyncio.sleep(0)
    )
    monkeypatch.setattr(acp_mod.shutil, "which", lambda b: b)


def test_spawn_env_none_without_child_env(monkeypatch):
    """No `child_env` → env=None (inherit) — standalone use keeps the
    legacy behavior."""
    seen = {}
    _stub_spawn_capture(monkeypatch, seen)
    monkeypatch.setenv("DEVIN_ACP_API_KEY", "k")
    conn = make_conn(run_as=_current_user())
    run(conn.ensure_started())
    assert seen["env"] is None


def test_spawn_env_child_env_factory(monkeypatch):
    """`child_env` is invoked per spawn and its result passed verbatim —
    the broker's allowlist filter replaces inheritance."""
    seen = {}
    _stub_spawn_capture(monkeypatch, seen)
    monkeypatch.setenv("DEVIN_ACP_API_KEY", "k")
    calls = []
    conn = make_conn(
        run_as=_current_user(),
        child_env=lambda: calls.append(1) or {"CLEAN": "1"},
    )
    run(conn.ensure_started())
    assert seen["env"] == {"CLEAN": "1"}
    assert calls == [1]


def test_spawn_check_uses_child_env(monkeypatch):
    """The `--version` preflight gets the same filtered env as the
    live spawn."""
    import asyncio as aio

    from devin_acp import acp as acp_mod

    seen = {}

    async def fake_exec(*argv, **kwargs):
        seen["env"] = kwargs.get("env")
        proc = type(
            "P",
            (),
            {
                "returncode": 0,
                "communicate": lambda self: aio.sleep(
                    0, result=(b"", b"")
                ),
            },
        )()
        return proc

    monkeypatch.setattr(aio, "create_subprocess_exec", fake_exec)
    conn = make_conn(
        run_as=_current_user(),
        acp_wrapper="/bin/sh",
        child_env=lambda: {"CLEAN": "1"},
    )
    run(conn._spawn_check())
    assert seen["env"] == {"CLEAN": "1"}
