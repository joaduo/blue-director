"""Tests for the `__cmd:` tool-call directive — script resolution and
reply shaping with a stubbed `secretary-tools` runner."""
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from echo_acp.agent import Agent, _Session


def _stub(tmp_path, body="#!/bin/sh\necho '{\"ok\": true}'\n"):
    d = tmp_path / "scripts"
    d.mkdir(exist_ok=True)
    p = d / "secretary-tools"
    p.write_text(body)
    p.chmod(0o755)
    return p


def _reply(text, cwd=""):
    return asyncio.run(Agent()._reply(_Session("s1", cwd=cwd), text))


def test_cmd_runs_workspace_script(tmp_path):
    _stub(tmp_path)
    out = _reply("__cmd:list_projects", cwd=str(tmp_path))
    assert json.loads(out) == {"ok": True}


def test_cmd_passes_json_args(tmp_path):
    _stub(
        tmp_path,
        "#!/bin/sh\nprintf '%s|%s' \"$1\" \"$2\"\n",
    )
    out = _reply('__cmd:project_create {"name":"t"}', cwd=str(tmp_path))
    assert out == 'project_create|{"name":"t"}'


def test_cmd_failure_surfaces_stderr(tmp_path):
    _stub(tmp_path, "#!/bin/sh\necho boom >&2\nexit 3\n")
    out = json.loads(_reply("__cmd:bad", cwd=str(tmp_path)))
    assert "exited 3" in out["error"]
    assert "boom" in out["stderr"]


def test_cmd_no_script_is_an_error(tmp_path):
    out = json.loads(_reply("__cmd:x", cwd=str(tmp_path)))
    assert "no secretary-tools" in out["error"]


def test_cmd_disabled_echoes_verbatim(tmp_path, monkeypatch):
    _stub(tmp_path)
    monkeypatch.setenv("ECHO_ACP_TOOLCALLS", "0")
    assert _reply("__cmd:list_projects", cwd=str(tmp_path)) == (
        "__cmd:list_projects"
    )


def test_cmd_env_override(tmp_path, monkeypatch):
    _stub(tmp_path)
    other = tmp_path / "elsewhere-tools"
    other.write_text("#!/bin/sh\necho override\n")
    other.chmod(0o755)
    monkeypatch.setenv("ECHO_ACP_TOOLS", str(other))
    assert _reply("__cmd:x", cwd=str(tmp_path)) == "override"


def test_cmd_unwraps_secretary_wrapping(tmp_path):
    _stub(tmp_path)
    wrapped = (
        "[System note: resume transcript …]\nReply only to what follows.]\n"
        "__cmd:list_projects"
        "\n\n[System note: pick a title]"
    )
    assert json.loads(_reply(wrapped, cwd=str(tmp_path))) == {"ok": True}
