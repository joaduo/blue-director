import yaml
from fastapi.testclient import TestClient

from port_keeper.app import create_app
from port_keeper.settings import Settings

PORT_RANGE = (39000, 39049)


def make_client(tmp_path, chunk_size=10):
    settings = Settings(
        host="127.0.0.1",
        port=3000,
        port_range=PORT_RANGE,
        chunk_size=chunk_size,
        registry_path=tmp_path / "registry.yaml",
        config_path=tmp_path / "port_keeper.yaml",
    )
    return TestClient(create_app(settings))


def test_healthz(tmp_path):
    assert make_client(tmp_path).get("/healthz").json() == {"status": "ok"}


def test_register_and_reregister(tmp_path):
    client = make_client(tmp_path)
    body = {"group": "blue-agent", "env": "dev", "role": "agent-server"}
    first = client.post("/register", json=body).json()
    assert first["port"] == 39000
    assert client.post("/register", json=body).json()["port"] == 39000


def test_register_with_token_then_resolve(tmp_path):
    client = make_client(tmp_path)
    body = {
        "group": "blue-agent",
        "env": "dev",
        "role": "agent-server",
        "want_token": True,
    }
    # Seed the master key first — /identity mints only for it.
    (tmp_path / "registry.yaml").write_text(
        yaml.safe_dump(
            {"version": 2, "services": [], "master": {"key": "mk-1"}}
        )
    )
    ident = {k: body[k] for k in ("group", "env", "role")}
    assert client.post("/identity", json=ident).status_code == 403
    minted = client.post(
        "/identity",
        json=ident,
        headers={"Authorization": "Bearer mk-1"},
    ).json()["identity_key"]
    assert minted

    # Unauthenticated callers get the port but never the token.
    assert client.post("/register", json=body).json()["token"] is None

    bearer = {"Authorization": f"Bearer {minted}"}
    resolved = client.post("/resolve", json=body, headers=bearer).json()
    assert resolved["port"] == 39000
    token = resolved["token"]
    assert token
    # The master reads it too; a foreign identity does not.
    assert (
        client.post(
            "/resolve", json=body,
            headers={"Authorization": "Bearer mk-1"},
        ).json()["token"]
        == token
    )
    assert (
        client.post(
            "/resolve", json=body,
            headers={"Authorization": "Bearer wrong"},
        ).json()["token"]
        is None
    )


def test_credentials_acl(tmp_path):
    """The /credentials vault: self-read, grants, master, rejection."""
    registry = tmp_path / "registry.yaml"
    registry.write_text(
        yaml.safe_dump(
            {
                "version": 2,
                "services": [
                    {
                        "group": "g",
                        "env": "dev",
                        "role": "api",
                        "port": 39010,
                        "token": "api-token",
                    }
                ],
                "credentials": {
                    "g/dev/api": {
                        "identity_key": "ik-api",
                        "secrets": {"GEMINI_API_KEY": "gm-1"},
                    },
                    "g/dev/voice": {"identity_key": "ik-voice"},
                },
                "grants": {
                    "g/dev/voice": ["g/dev/api", "g/dev/api:EXTRA"],
                },
                "master": {"key": "mk-1"},
            }
        )
    )
    client = make_client(tmp_path)

    # Unauthenticated → 401; foreign identity → 403.
    body = {"group": "g", "env": "dev", "role": "api"}
    assert client.post("/credentials", json=body).status_code == 401
    assert (
        client.post(
            "/credentials", json=body,
            headers={"Authorization": "Bearer nope"},
        ).status_code
        == 401
    )

    # Self-read: access token and own secret.
    api_key = {"Authorization": "Bearer ik-api"}
    assert (
        client.post("/credentials", json=body, headers=api_key)
        .json()["value"]
        == "api-token"
    )
    secret = client.post(
        "/credentials", json={**body, "name": "GEMINI_API_KEY"},
        headers=api_key,
    ).json()
    assert secret["value"] == "gm-1"

    # Granted caller reads the token but NOT an unlisted secret.
    voice = {"Authorization": "Bearer ik-voice"}
    assert (
        client.post("/credentials", json=body, headers=voice)
        .json()["value"]
        == "api-token"
    )
    assert (
        client.post(
            "/credentials", json={**body, "name": "GEMINI_API_KEY"},
            headers=voice,
        ).status_code
        == 403
    )

    # The master reads anything.
    assert (
        client.post(
            "/credentials", json={**body, "name": "GEMINI_API_KEY"},
            headers={"Authorization": "Bearer mk-1"},
        ).json()["value"]
        == "gm-1"
    )


def test_credentials_mints_token_for_registered_service(tmp_path):
    """A service with a port record but no token gets one on demand."""
    client = make_client(tmp_path)
    registry = tmp_path / "registry.yaml"
    registry.write_text(
        yaml.safe_dump(
            {
                "version": 2,
                "services": [
                    {"group": "g", "env": "dev", "role": "api", "port": 39010}
                ],
                "credentials": {"g/dev/api": {"identity_key": "ik"}},
                "master": {"key": "mk"},
            }
        )
    )
    body = {"group": "g", "env": "dev", "role": "api"}
    got = client.post(
        "/credentials", json=body,
        headers={"Authorization": "Bearer ik"},
    ).json()
    assert got["name"] == "token" and got["value"]
    # Stable across calls (persisted).
    again = client.post(
        "/credentials", json=body,
        headers={"Authorization": "Bearer mk"},
    ).json()
    assert again["value"] == got["value"]


def test_identity_key_never_leaves_via_credentials(tmp_path):
    """Only the master can mint; a role can't read another's key."""
    registry = tmp_path / "registry.yaml"
    registry.write_text(
        yaml.safe_dump(
            {
                "version": 2,
                "services": [],
                "credentials": {"g/dev/a": {"identity_key": "ik-a"}},
                "master": {"key": "mk"},
            }
        )
    )
    client = make_client(tmp_path)
    assert (
        client.post(
            "/identity",
            json={"group": "g", "env": "dev", "role": "b"},
            headers={"Authorization": "Bearer ik-a"},
        ).status_code
        == 403
    )


def test_resolve_without_token_returns_null(tmp_path):
    client = make_client(tmp_path)
    body = {"group": "g", "env": "dev", "role": "api"}
    client.post("/register", json=body)
    resolved = client.post("/resolve", json=body).json()
    assert resolved["token"] is None


def test_lookup_and_404s(tmp_path):
    client = make_client(tmp_path)
    client.post("/register", json={"group": "g", "env": "dev", "role": "api"})

    got = client.get("/services/g/dev/api").json()
    assert got["port"] == 39000
    assert "token" not in got

    assert client.get("/services/g/dev/nope").status_code == 404
    assert (
        client.post("/resolve", json={"group": "x", "env": "dev", "role": "api"})
        .status_code
        == 404
    )


def test_list_services(tmp_path):
    client = make_client(tmp_path)
    client.post("/register", json={"group": "g", "env": "dev", "role": "a"})
    client.post("/register", json={"group": "g", "env": "dev", "role": "b"})
    services = client.get("/services").json()
    assert [s["port"] for s in services] == [39000, 39001]


def test_chunk_full_returns_507(tmp_path):
    client = make_client(tmp_path, chunk_size=1)
    assert (
        client.post("/register", json={"group": "g", "env": "dev", "role": "a"})
        .status_code
        == 200
    )
    resp = client.post(
        "/register", json={"group": "g", "env": "dev", "role": "b"}
    )
    assert resp.status_code == 507


def test_manual_yaml_edit_is_picked_up(tmp_path):
    client = make_client(tmp_path)
    registry_path = tmp_path / "registry.yaml"
    registry_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "services": [
                    {
                        "group": "hand",
                        "env": "dev",
                        "role": "api",
                        "port": 39005,
                        "token": "manual-token",
                    }
                ],
            }
        )
    )
    got = client.get("/services/hand/dev/api")
    assert got.status_code == 200
    assert got.json()["port"] == 39005


def test_validation_requires_all_fields(tmp_path):
    client = make_client(tmp_path)
    resp = client.post("/register", json={"group": "g"})
    assert resp.status_code == 422


def test_validation_rejects_slash_in_names(tmp_path):
    client = make_client(tmp_path)
    for field in ("group", "env", "role"):
        body = {"group": "g", "env": "dev", "role": "api"}
        body[field] = "a/b"
        assert client.post("/register", json=body).status_code == 422


def write_config(path, groups=None):
    config = {"port_range": list(PORT_RANGE), "chunk_size": 10}
    if groups is not None:
        config["groups"] = groups
    path.write_text(yaml.safe_dump(config))


def test_launch_profile_served(tmp_path):
    config_path = tmp_path / "port_keeper.yaml"
    write_config(
        config_path,
        groups={
            "blue-secretary": {
                "dev": {
                    "folder": "/Users/me/src/blue-secretary",
                    "sidecar_dir": "/Users/me/src/libs/blue-agent",
                    "roles": ["voice-server", "blue-director"],
                }
            }
        },
    )
    settings = Settings(
        host="127.0.0.1",
        port=3000,
        port_range=PORT_RANGE,
        chunk_size=10,
        registry_path=tmp_path / "registry.yaml",
        config_path=config_path,
    )
    client = TestClient(create_app(settings))

    got = client.get("/launch/blue-secretary/dev")
    assert got.status_code == 200
    assert got.json()["folder"] == "/Users/me/src/blue-secretary"
    assert got.json()["roles"] == ["voice-server", "blue-director"]

    assert client.get("/launch/blue-secretary/beta").status_code == 404
    assert client.get("/launch/other/dev").status_code == 404


def test_launch_profile_404_without_groups(tmp_path):
    assert make_client(tmp_path).get("/launch/g/dev").status_code == 404


def test_launch_profile_picks_up_config_edits(tmp_path):
    config_path = tmp_path / "port_keeper.yaml"
    write_config(config_path)
    settings = Settings(
        host="127.0.0.1",
        port=3000,
        port_range=PORT_RANGE,
        chunk_size=10,
        registry_path=tmp_path / "registry.yaml",
        config_path=config_path,
    )
    client = TestClient(create_app(settings))
    assert client.get("/launch/g/dev").status_code == 404

    write_config(config_path, groups={"g": {"dev": {"folder": "/x"}}})
    assert client.get("/launch/g/dev").json() == {"folder": "/x"}


def test_foreign_browser_origin_is_refused(tmp_path, monkeypatch):
    monkeypatch.delenv("PKEEPER_SERVER_ALLOW_ORIGIN", raising=False)
    client = make_client(tmp_path)
    foreign = {"Origin": "https://evil.example"}
    assert client.get("/healthz", headers=foreign).status_code == 403
    assert client.get("/healthz").status_code == 200
    local = {"Origin": "http://localhost:5177"}
    assert client.get("/healthz", headers=local).status_code == 200
    assert client.get("/healthz", headers={"Origin": "null"}).status_code == 403


def test_allow_origin_list(tmp_path, monkeypatch):
    monkeypatch.setenv("PKEEPER_SERVER_ALLOW_ORIGIN", "10.0.0.5, .ts.net")
    client = make_client(tmp_path)

    def status(origin):
        return client.get("/healthz", headers={"Origin": origin}).status_code

    assert status("http://10.0.0.5:8022") == 200
    assert status("https://s.example.ts.net:8443") == 200
    assert status("https://ts.net.evil.example") == 403


def test_scoped_minter_mints_within_scope_only(tmp_path):
    """A minter identity may mint inside its declared scope; anything
    outside is 403. Scope lives in registry minters — not grants."""
    (tmp_path / "registry.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 2,
                "services": [],
                "master": {"key": "mk-1"},
                "credentials": {
                    "blue-secretary/dev/launcher": {
                        "identity_key": "ik-minter"
                    }
                },
                "minters": {
                    "blue-secretary/dev/launcher": [
                        "blue-secretary/dev/*"
                    ]
                },
            }
        )
    )
    client = make_client(tmp_path)
    bearer = {"Authorization": "Bearer ik-minter"}
    in_scope = {
        "group": "blue-secretary",
        "env": "dev",
        "role": "agent-server",
    }
    minted = client.post("/identity", json=in_scope, headers=bearer)
    assert minted.status_code == 200
    assert minted.json()["identity_key"]
    # Outside the scope → 403.
    for body in (
        {"group": "blue-secretary", "env": "test", "role": "agent-server"},
        {"group": "other", "env": "dev", "role": "r"},
    ):
        assert client.post("/identity", json=body, headers=bearer).status_code == 403
    # A plain role identity with no minter scope → still 403.
    (tmp_path / "registry.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 2,
                "services": [],
                "master": {"key": "mk-1"},
                "credentials": {"g/dev/x": {"identity_key": "ik-plain"}},
            }
        )
    )
    assert (
        client.post(
            "/identity",
            json=in_scope,
            headers={"Authorization": "Bearer ik-plain"},
        ).status_code
        == 403
    )
