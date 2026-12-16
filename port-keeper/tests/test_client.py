import socket
import threading
import time

import pytest
import uvicorn
import yaml

from port_keeper import client
from port_keeper.app import create_app
from port_keeper.settings import Settings

KEEPER_PORT = 38100
PORT_RANGE = (39000, 39049)


@pytest.fixture
def keeper(tmp_path, monkeypatch):
    # Hermetic addressing: point PORT_KEEPER_CONFIG at the test file so
    # `server_url:` from a real user config can't redirect calls to a
    # live daemon.
    monkeypatch.setenv(
        "PORT_KEEPER_CONFIG", str(tmp_path / "port_keeper.yaml")
    )
    settings = Settings(
        host="127.0.0.1",
        port=KEEPER_PORT,
        port_range=PORT_RANGE,
        chunk_size=10,
        registry_path=tmp_path / "registry.yaml",
        config_path=tmp_path / "port_keeper.yaml",
    )
    config = uvicorn.Config(
        create_app(settings), host="127.0.0.1", port=KEEPER_PORT,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started:
        if time.monotonic() >= deadline:
            raise TimeoutError("test server did not start")
        time.sleep(0.05)
    yield
    server.should_exit = True
    thread.join(timeout=5)


def test_register_returns_port_and_token(keeper, tmp_path, monkeypatch):
    # Unauthenticated register withholds the token; the master key
    # (or a granted identity) reads it.
    (tmp_path / "registry.yaml").write_text(
        yaml.safe_dump(
            {"version": 2, "services": [], "master": {"key": "mk"}}
        )
    )
    svc = client.register(
        "blue-agent", "dev", "agent-server",
        want_token=True, keeper_port=KEEPER_PORT, mode="http",
    )
    assert svc.port == 39000
    assert svc.token is None

    monkeypatch.setenv("PKEEPER_MASTER_KEY", "mk")
    svc = client.register(
        "blue-agent", "dev", "agent-server",
        want_token=True, keeper_port=KEEPER_PORT, mode="http",
    )
    assert svc.token


def test_register_is_idempotent(keeper):
    first = client.register("g", "dev", "api", keeper_port=KEEPER_PORT, mode="http")
    again = client.register("g", "dev", "api", keeper_port=KEEPER_PORT, mode="http")
    assert again == first


def test_resolve(keeper, tmp_path, monkeypatch):
    (tmp_path / "registry.yaml").write_text(
        yaml.safe_dump(
            {"version": 2, "services": [], "master": {"key": "mk"}}
        )
    )
    monkeypatch.setenv("PKEEPER_MASTER_KEY", "mk")
    registered = client.register(
        "g", "dev", "api", want_token=True, keeper_port=KEEPER_PORT, mode="http"
    )
    resolved = client.resolve("g", "dev", "api", keeper_port=KEEPER_PORT, mode="http")
    assert resolved == registered
    assert resolved.token
    # Without the key the same call redacts the token.
    monkeypatch.delenv("PKEEPER_MASTER_KEY")
    assert client.resolve(
        "g", "dev", "api", keeper_port=KEEPER_PORT, mode="http"
    ).token is None


def test_resolve_unknown_raises_not_found(keeper):
    with pytest.raises(client.ServiceNotFoundError):
        client.resolve("ghost", "dev", "api", keeper_port=KEEPER_PORT, mode="http")


def test_unreachable_raises_port_keeper_error(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "PORT_KEEPER_CONFIG", str(tmp_path / "none.yaml")
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
    with pytest.raises(client.PortKeeperError):
        client.register("g", "dev", "api", keeper_port=dead_port, wait=0, mode="http")


def test_invalid_identity_rejected_client_side():
    with pytest.raises(ValueError):
        client.register("bad group", "dev", "api", wait=0, mode="http")


def write_direct_config(tmp_path):
    cfg = tmp_path / "port_keeper.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "port_range": list(PORT_RANGE),
                "chunk_size": 10,
                "registry": str(tmp_path / "registry.yaml"),
            }
        )
    )
    return cfg


def test_direct_register_and_resolve(tmp_path):
    cfg = write_direct_config(tmp_path)
    svc = client.register(
        "g", "dev", "api",
        want_token=True, mode="direct", config_path=str(cfg),
    )
    assert svc.port == 39000
    assert svc.token
    resolved = client.resolve(
        "g", "dev", "api", mode="direct", config_path=str(cfg)
    )
    assert resolved == svc


def test_direct_resolve_unknown(tmp_path):
    cfg = write_direct_config(tmp_path)
    with pytest.raises(client.ServiceNotFoundError):
        client.resolve(
            "ghost", "dev", "api", mode="direct", config_path=str(cfg)
        )


def test_direct_mode_persists_to_yaml(tmp_path):
    cfg = write_direct_config(tmp_path)
    client.register("g", "dev", "api", mode="direct", config_path=str(cfg))
    data = yaml.safe_load((tmp_path / "registry.yaml").read_text())
    assert data["services"][0]["port"] == 39000


def test_launch_profile_over_http(keeper, tmp_path):
    (tmp_path / "port_keeper.yaml").write_text(yaml.safe_dump({
        "groups": {"g": {"dev": {"folder": "/x y", "roles": ["a", "b"]}}},
    }))
    assert client.launch("g", "dev", keeper_port=KEEPER_PORT) == {
        "folder": "/x y", "roles": ["a", "b"],
    }
    with pytest.raises(client.ServiceNotFoundError):
        client.launch("g", "beta", keeper_port=KEEPER_PORT)


def test_cli_register_get_launch(keeper, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PKEEPER_SERVER_URL", f"http://127.0.0.1:{KEEPER_PORT}")
    (tmp_path / "port_keeper.yaml").write_text(yaml.safe_dump({
        "groups": {"g": {"dev": {"folder": "/x y", "roles": ["a", "b"]}}},
    }))
    assert client.main(["register", "g", "dev", "api", "--field", "port"]) == 0
    port = capsys.readouterr().out.strip()
    assert port.isdigit()
    assert client.main(["get", "g/dev/api", "-f", "port"]) == 0
    assert capsys.readouterr().out.strip() == port
    assert client.main(["get", "g", "dev", "api", "-f", "token"]) == 1
    assert client.main(["launch", "g", "dev"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "FOLDER='/x y'", "ROLES='a b'",
    ]
    assert client.main(["launch", "g", "dev", "roles"]) == 0
    assert capsys.readouterr().out.strip() == "a b"
    assert client.main(["launch", "g", "beta"]) == 1
    assert client.main(["get", "g", "dev", "nope"]) == 1


# ----------------------------------------------------------------------
# Keeper — the unified client: HTTP daemon first, `pkeeper` CLI second
# ----------------------------------------------------------------------


def _clean_env(tmp_path):
    """A hermetic process env for Keeper tests — PATH holds only the
    test's bin dir, HOME points at tmp_path (no real
    ~/.local/bin/pkeeper, no real port_keeper.yaml)."""
    return {
        "PATH": str(tmp_path / "bin"),
        "HOME": str(tmp_path),
        "PORT_KEEPER_CONFIG": str(tmp_path / "none.yaml"),
    }


def _dead_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _fake_pkeeper(bin_dir, body: str):
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake = bin_dir / "pkeeper"
    fake.write_text(body)
    fake.chmod(0o755)
    return fake


def test_keeper_http_first(keeper, tmp_path):
    k = client.Keeper(
        server_url=f"http://127.0.0.1:{KEEPER_PORT}",
        env=_clean_env(tmp_path),
    )
    svc = k.register("g", "dev", "api")
    assert svc.port == 39000
    assert k.resolve("g", "dev", "api") == svc
    assert k.http_error is None and k.cli_error is None


def test_keeper_role_unregistered_is_not_found(keeper, tmp_path):
    k = client.Keeper(
        server_url=f"http://127.0.0.1:{KEEPER_PORT}",
        env=_clean_env(tmp_path),
        wait=0,
    )
    with pytest.raises(client.ServiceNotFoundError):
        k.resolve("ghost", "dev", "api")


def test_keeper_cli_fallback_when_daemon_down(tmp_path):
    _fake_pkeeper(
        tmp_path / "bin",
        "#!/bin/sh\necho '{\"group\": \"g\", \"env\": \"dev\", "
        "\"role\": \"api\", \"port\": 39001, \"token\": null}'",
    )
    k = client.Keeper(
        keeper_port=_dead_port(), env=_clean_env(tmp_path), wait=0
    )
    svc = k.resolve("g", "dev", "api")
    assert svc.port == 39001
    assert k.http_error is not None and k.cli_error is None


def test_keeper_failure_reports_both_causes(tmp_path):
    k = client.Keeper(
        keeper_port=_dead_port(), env=_clean_env(tmp_path), wait=0
    )
    with pytest.raises(client.PortKeeperError) as err:
        k.resolve("g", "dev", "api")
    msg = str(err.value)
    assert "unreachable" in msg
    assert "pkeeper not found" in msg
    assert "PATH=" in msg  # the error says where it looked


def test_keeper_cli_not_found_maps_to_service_not_found(tmp_path):
    _fake_pkeeper(
        tmp_path / "bin",
        "#!/bin/sh\necho 'g/dev/api: not found' >&2\nexit 1",
    )
    k = client.Keeper(
        keeper_port=_dead_port(), env=_clean_env(tmp_path), wait=0
    )
    with pytest.raises(client.ServiceNotFoundError):
        k.resolve("g", "dev", "api")


def test_keeper_cli_disabled_is_http_only(tmp_path):
    k = client.Keeper(
        keeper_port=_dead_port(),
        env=_clean_env(tmp_path),
        wait=0,
        cli=False,
    )
    with pytest.raises(client.PortKeeperError) as err:
        k.resolve("g", "dev", "api")
    assert "unreachable" in str(err.value)


def test_pkeeper_bin_and_run_cli_errors(tmp_path):
    env = _clean_env(tmp_path)
    assert client.pkeeper_bin(env) is None
    with pytest.raises(client.KeeperCliError) as err:
        client.run_cli("get", "g", "dev", "api", env=env)
    assert err.value.returncode is None
    assert "pkeeper not found" in str(err.value)

    _fake_pkeeper(tmp_path / "bin", "#!/bin/sh\necho bad >&2\nexit 3")
    assert client.pkeeper_bin(env) == str(tmp_path / "bin" / "pkeeper")
    with pytest.raises(client.KeeperCliError) as err:
        client.run_cli("get", "g", env=env)
    assert err.value.returncode == 3
    assert err.value.stderr == "bad"
    assert not err.value.not_found


def test_pkeeper_bin_home_fallback(tmp_path):
    home_bin = tmp_path / ".local" / "bin"
    _fake_pkeeper(home_bin, "#!/bin/sh\n")
    env = {"PATH": "/nonexistent", "HOME": str(tmp_path)}
    assert client.pkeeper_bin(env) == str(home_bin / "pkeeper")


def test_env_create_mint_release(keeper, tmp_path, monkeypatch, capsys):
    import json

    monkeypatch.setenv("PORT_KEEPER_PORT", str(KEEPER_PORT))
    monkeypatch.delenv("PKEEPER_MASTER_KEY", raising=False)
    monkeypatch.setenv("PORT_KEEPER_CONFIG", str(tmp_path / "none.yaml"))
    assert client.main(["env", "create", "blue-secretary", "--ttl", "600"]) == 0
    env = json.loads(capsys.readouterr().out)
    name, key = env["env"], env["minter_key"]
    assert env["expires_at"] - env["created_at"] == 600

    # Without the key: release is refused client-side.
    assert client.main(["env", "release", f"blue-secretary/{name}"]) == 1
    capsys.readouterr()

    monkeypatch.setenv("PKEEPER_MASTER_KEY", key)
    assert client.main(["identity", "blue-secretary", name, "voice-server"]) == 0
    assert capsys.readouterr().out.strip()
    assert client.main(["identity", "blue-secretary", "dev", "voice-server"]) == 1
    capsys.readouterr()

    assert client.main(["env", "list"]) == 0
    assert name in capsys.readouterr().out
    assert client.main(["env", "release", "blue-secretary", name]) == 0
    assert client.main(["env", "get", "blue-secretary", name]) == 1
    assert client.env_list(keeper_port=KEEPER_PORT) == []


def test_secret_write_client_functions_over_http(keeper, tmp_path, monkeypatch):
    """The write path end-to-end: client.py PUT/DELETE/GET against a
    real daemon, grants seeded in registry.yaml."""
    (tmp_path / "registry.yaml").write_text(yaml.safe_dump({
        "version": 3,
        "services": [],
        "credentials": {
            "g/dev/api": {"identity_key": "ik-api"},
            "g/dev/voice": {"identity_key": "ik-voice"},
        },
        "grants": {"g/dev/api": [
            {"action": ["create", "update"], "resource": "g/dev/voice:*"},
        ]},
        "master": {"key": "mk"},
    }))
    url = f"http://127.0.0.1:{KEEPER_PORT}"
    kw = {"server_url": url, "wait": 1}

    # No key → client-side refusal; a read grant alone → 403.
    with pytest.raises(client.PortKeeperAuthError):
        client.secret_write("g", "dev", "voice", "K", "v", key=None, **kw)
    with pytest.raises(client.PortKeeperAuthError):
        client.secret_write(
            "g", "dev", "voice", "K", "v", key="ik-voice", **kw
        )

    api = "ik-api"
    assert (
        client.secret_write("g", "dev", "voice", "K1", "v1", key=api, **kw)
        == "created"
    )
    assert (
        client.secret_write("g", "dev", "voice", "K1", "v2", key=api, **kw)
        == "updated"
    )
    # mode pinning surfaces the keeper's verdicts.
    with pytest.raises(client.PortKeeperError, match="409"):
        client.secret_write(
            "g", "dev", "voice", "K1", "v", mode="create", key=api, **kw
        )
    with pytest.raises(client.ServiceNotFoundError):
        client.secret_write(
            "g", "dev", "voice", "K2", "v", mode="update", key=api, **kw
        )
    assert client.secret_names("g", "dev", "voice", key=api, **kw) == ["K1"]

    # delete was never granted → 403; the master bypasses.
    with pytest.raises(client.PortKeeperAuthError):
        client.secret_delete("g", "dev", "voice", "K1", key=api, **kw)
    client.secret_delete("g", "dev", "voice", "K1", key="mk", **kw)
    assert client.secret_names("g", "dev", "voice", key="mk", **kw) == []


def test_secret_write_keeper_class(keeper, tmp_path, monkeypatch):
    """Keeper.secret_write/secret_delete/secret_names — the HTTP ops
    tests and host tools share."""
    (tmp_path / "registry.yaml").write_text(yaml.safe_dump({
        "version": 3,
        "services": [],
        "credentials": {"g/dev/api": {"identity_key": "ik-api"}},
        "grants": {"g/dev/api": [
            {"action": ["create", "update", "delete"],
             "resource": "g/dev/*:*"},
        ]},
        "master": {"key": "mk"},
    }))
    monkeypatch.delenv("PKEEPER_MASTER_KEY", raising=False)
    monkeypatch.delenv("PKEEPER_IDENTITY_KEY", raising=False)
    k = client.Keeper(server_url=f"http://127.0.0.1:{KEEPER_PORT}", wait=1)
    assert (
        k.secret_write("g", "dev", "api", "TOK", "v", key="ik-api")
        == "created"
    )
    assert k.secret_names("g", "dev", "api", key="ik-api") == ["TOK"]
    k.secret_delete("g", "dev", "api", "TOK", key="ik-api")
    assert k.secret_names("g", "dev", "api", key="ik-api") == []
