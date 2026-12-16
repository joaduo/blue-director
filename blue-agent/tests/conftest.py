import pytest


@pytest.fixture(autouse=True)
def _no_git_safe_directory(monkeypatch):
    """Tests never touch a real agent ~/.gitconfig: safe.directory
    registration (sudo -> libexec helper) is off unless a test opts in
    (see test_safe_directory.py)."""
    monkeypatch.setenv("BLUE_AGENT_GIT_SAFE_DIRECTORY", "off")


@pytest.fixture(autouse=True)
def _open_auth_gate(monkeypatch):
    """API tests run without keeper credentials — the Bearer gate
    fails closed, so they opt into explicit open mode (the same
    BLUE_AGENT_NO_AUTH a dev launch would set). Gate behavior itself
    is covered in test_netaccess.py."""
    monkeypatch.setenv("BLUE_AGENT_NO_AUTH", "1")
