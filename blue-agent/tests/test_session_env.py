"""Session env allowlist — filtering, masking, the generated sudoers
env_keep list and the POSIX scrub block embedded in the libexec
wrappers."""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blue_agent.session_env import (
    ENV_SCRUB_SH,
    SESSION_ENV_BROKER_VARS,
    SESSION_ENV_NAMES,
    SESSION_ENV_PREFIXES,
    masked_env,
    session_allowed,
    session_env,
    sudoers_env_keep,
)

POISON = {
    "PKEEPER_IDENTITY_KEY": "k",
    "PKEEPER_IDENTITY": "g/e/r",
    "PKEEPER_GROUP": "g",
    "PKEEPER_ENV": "dev",
    "PKEEPER_SERVER_URL": "http://127.0.0.1:3000",
    "PORT_KEEPER_PORT": "3000",
    "GEMINI_API_KEY": "g",
    "GROQ_API_KEY": "g",
    "DEVIN_API_KEY": "d",
    "MY_SECRET": "s",
    "SOME_TOKEN": "t",
    "RANDOM_KEY": "k",
    "VIRTUAL_ENV": "/x",
}


def test_session_env_keeps_only_allowlist():
    environ = {
        **POISON,
        "HOME": "/h",
        "PATH": "/p",
        "ANTHROPIC_API_KEY": "a",
        "CLAUDE_CONFIG_DIR": "/c",
        "CLAUDE_CODE_OAUTH_TOKEN": "t",
        "LC_ALL": "en_US.UTF-8",
        "SSH_AUTH_SOCK": "/sock",
        "http_proxy": "http://proxy",
        "IS_SANDBOX": "1",
    }
    env = session_env(environ=environ)
    for name in POISON:
        assert name not in env
    for name in (
        "HOME", "PATH", "ANTHROPIC_API_KEY", "CLAUDE_CONFIG_DIR",
        "CLAUDE_CODE_OAUTH_TOKEN", "LC_ALL", "SSH_AUTH_SOCK",
        "http_proxy", "IS_SANDBOX",
    ):
        assert env[name] == environ[name]


def test_session_env_extra_overrides():
    env = session_env({"BLUE_AGENT_RUN_AS": "work"}, environ={"HOME": "/h", **POISON})
    assert env == {"HOME": "/h", "BLUE_AGENT_RUN_AS": "work"}


def test_masked_env_empties_non_allowlisted():
    env = masked_env(environ={
        **POISON, "HOME": "/h", "ANTHROPIC_API_KEY": "a",
        "CLAUDE_CODE_OAUTH_TOKEN": "t",
    })
    assert env["HOME"] == "/h"
    assert env["ANTHROPIC_API_KEY"] == "a"
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "t"
    for name in POISON:
        assert env[name] == ""


def test_sudoers_env_keep_is_allowlist_minus_managed():
    keep = sudoers_env_keep().split()
    # Prefixes travel as sudo globs; broker vars are exact.
    for p in SESSION_ENV_PREFIXES:
        assert f"{p}*" in keep
    for v in SESSION_ENV_BROKER_VARS:
        assert v in keep
    # env_reset already supplies these for the target user — keeping
    # the caller's values would leak wrong per-user paths.
    for v in (
        "HOME", "USER", "LOGNAME", "SHELL", "PATH", "TMPDIR",
        "XDG_RUNTIME_DIR", "SSH_AUTH_SOCK", "XAUTHORITY",
    ):
        assert v not in keep
    # Everything else on the exact list is kept.
    assert "HTTP_PROXY" in keep and "no_proxy" in keep and "LANG" in keep


def test_env_scrub_sh_filters_poisoned_env():
    """The wrapper scrub leaves only allowlisted names — same-user
    spawn parity with the broker-side filter."""
    environ = dict(os.environ)
    environ.update(POISON)
    environ.update({"ANTHROPIC_API_KEY": "a", "MY_ALLOWED_MARKER": ""})
    out = subprocess.run(
        ["/bin/sh", "-c", ENV_SCRUB_SH + "env | sort"],
        env=environ,
        capture_output=True,
        text=True,
        check=True,
    )
    names = {
        line.split("=", 1)[0] for line in out.stdout.splitlines()
    }
    # `_` is set by the shell itself (points at the env binary) —
    # not an inherited var.
    names.discard("_")
    assert "ANTHROPIC_API_KEY" in names
    leaked = [n for n in names if not session_allowed(n)]
    assert not leaked
    for name in POISON:
        assert name not in names


def test_scrub_survives_weird_values():
    """Values containing newlines/equal signs can't smuggle names."""
    environ = dict(os.environ)
    environ.update(
        {
            "WEIRD": "line1\nEVIL=1\nPATH=/evil",
            "PKEEPER_IDENTITY_KEY": "k",
        }
    )
    out = subprocess.run(
        ["/bin/sh", "-c", ENV_SCRUB_SH + "env | sort"],
        env=environ,
        capture_output=True,
        text=True,
        check=True,
    )
    names = {line.split("=", 1)[0] for line in out.stdout.splitlines()}
    names.discard("_")
    leaked = [n for n in names if not session_allowed(n)]
    assert not leaked
