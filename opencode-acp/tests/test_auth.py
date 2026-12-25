"""opencode_auth_state resolution order: env override -> the
`~/.local/share/opencode/auth.json` store -> active `credential` rows
in `opencode.db` (the 2.6.x store) -> missing/unknown."""
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from opencode_acp.acp import (
    OPENCODE_AUTH_ENV,
    OpencodeConnection,
    opencode_auth_state,
)


def _clear_auth_env(monkeypatch, tmp_path):
    """No inherited OPENCODE_API_KEY / store override — `home` dirs are
    tmp paths."""
    monkeypatch.delenv(OPENCODE_AUTH_ENV, raising=False)
    monkeypatch.delenv("OPENCODE_AUTH_DIR", raising=False)
    return tmp_path


def test_env_override_wins(monkeypatch, tmp_path):
    home = _clear_auth_env(monkeypatch, tmp_path)
    monkeypatch.setenv(OPENCODE_AUTH_ENV, "oc-test-key")
    store = home / ".local/share/opencode"
    store.mkdir(parents=True)
    (store / "auth.json").write_text("{}")
    state, detail = opencode_auth_state(str(home))
    assert state == "ok"
    assert detail == f"env:{OPENCODE_AUTH_ENV}"


def test_auth_store_resolves(monkeypatch, tmp_path):
    home = _clear_auth_env(monkeypatch, tmp_path)
    store = home / ".local/share/opencode"
    store.mkdir(parents=True)
    (store / "auth.json").write_text('{"provider": {"type": "api", "key": "x"}}')
    state, detail = opencode_auth_state(str(home))
    assert state == "ok"
    assert detail == str(store / "auth.json")


def test_missing_store_reports_missing(monkeypatch, tmp_path):
    home = _clear_auth_env(monkeypatch, tmp_path)
    state, detail = opencode_auth_state(str(home))
    assert state == "missing"
    assert "opencode auth login" in detail


def test_empty_store_is_missing(monkeypatch, tmp_path):
    home = _clear_auth_env(monkeypatch, tmp_path)
    store = home / ".local/share/opencode"
    store.mkdir(parents=True)
    (store / "auth.json").write_text("")
    state, detail = opencode_auth_state(str(home))
    assert state == "missing"


def test_auth_dir_env_override(monkeypatch, tmp_path):
    """OPENCODE_AUTH_DIR redirects the store lookup (custom installs)."""
    _clear_auth_env(monkeypatch, tmp_path)
    d = tmp_path / "opencode-auth"
    d.mkdir()
    (d / "auth.json").write_text("{}")
    monkeypatch.setenv("OPENCODE_AUTH_DIR", str(d))
    state, detail = opencode_auth_state(str(tmp_path))
    assert state == "ok"
    assert detail == str(d / "auth.json")


def _make_db(store_dir, rows):
    """A minimal opencode.db with a `credential` table (2.6.x store)."""
    db = sqlite3.connect(store_dir / "opencode.db")
    db.execute(
        "create table credential (integration_id text, active integer)"
    )
    db.executemany(
        "insert into credential values (?, ?)", rows
    )
    db.commit()
    db.close()


def test_db_credentials_resolve(monkeypatch, tmp_path):
    """`/connect` on 2.6.x stores provider keys in opencode.db — no
    auth.json at all."""
    home = _clear_auth_env(monkeypatch, tmp_path)
    store = home / ".local/share/opencode"
    store.mkdir(parents=True)
    _make_db(store, [("openrouter", 1)])
    state, detail = opencode_auth_state(str(home))
    assert state == "ok"
    assert "openrouter" in detail


def test_db_credentials_beat_empty_auth_store(monkeypatch, tmp_path):
    """Empty auth.json + live db credentials → ok (db is authoritative
    on 2.6.x)."""
    home = _clear_auth_env(monkeypatch, tmp_path)
    store = home / ".local/share/opencode"
    store.mkdir(parents=True)
    (store / "auth.json").write_text("")
    _make_db(store, [("openrouter", 1)])
    state, detail = opencode_auth_state(str(home))
    assert state == "ok"


def test_db_without_active_credentials_is_missing(monkeypatch, tmp_path):
    home = _clear_auth_env(monkeypatch, tmp_path)
    store = home / ".local/share/opencode"
    store.mkdir(parents=True)
    _make_db(store, [("openrouter", 0)])
    state, detail = opencode_auth_state(str(home))
    assert state == "missing"
    assert "no active credentials" in detail


def test_db_without_credential_table_is_unknown(monkeypatch, tmp_path):
    """An older/other-shaped db can't be inspected positively."""
    home = _clear_auth_env(monkeypatch, tmp_path)
    store = home / ".local/share/opencode"
    store.mkdir(parents=True)
    db = sqlite3.connect(store / "opencode.db")
    db.execute("create table session (id text)")
    db.commit()
    db.close()
    state, detail = opencode_auth_state(str(home))
    assert state == "unknown"


def test_preflight_missing_binary_raises(monkeypatch, tmp_path):
    """_preflight fails fast on a missing binary (auth is only a
    warning — provider-free models run unauthenticated)."""
    import pytest

    monkeypatch.delenv(OPENCODE_AUTH_ENV, raising=False)
    conn = OpencodeConnection(str(tmp_path / "no-such-opencode"))
    with pytest.raises(Exception) as ei:
        conn._preflight()
    assert "binary not found" in str(ei.value)


def test_preflight_warns_without_auth(monkeypatch, tmp_path, caplog):
    """Missing auth logs a warning but does not raise — spawn proceeds."""
    home = _clear_auth_env(monkeypatch, tmp_path)
    bin_path = tmp_path / "opencode"
    bin_path.write_text("#!/bin/sh\n")
    bin_path.chmod(0o755)
    conn = OpencodeConnection(str(bin_path), agent_home=str(home))
    import logging

    with caplog.at_level(logging.WARNING, logger="opencode_acp.acp"):
        conn._preflight()
    assert "opencode auth missing" in caplog.text


def test_preflight_ok_with_auth_store(monkeypatch, tmp_path, caplog):
    home = _clear_auth_env(monkeypatch, tmp_path)
    store = home / ".local/share/opencode"
    store.mkdir(parents=True)
    (store / "auth.json").write_text("{}")
    bin_path = tmp_path / "opencode"
    bin_path.write_text("#!/bin/sh\n")
    bin_path.chmod(0o755)
    conn = OpencodeConnection(str(bin_path), agent_home=str(home))
    import logging

    with caplog.at_level(logging.WARNING, logger="opencode_acp.acp"):
        conn._preflight()
    assert "opencode auth" not in caplog.text
