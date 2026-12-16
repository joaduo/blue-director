"""Human client credentials (registry `clients:` + /clients/verify):
the two-hash scheme — clients send H1 on the wire, the vault stores
scrypt(H1) and verifies without ever disclosing it."""
import hashlib

import yaml
from fastapi.testclient import TestClient

from port_keeper import clients as clients_mod
from port_keeper.app import create_app
from port_keeper.settings import Settings

PORT_RANGE = (39000, 39049)


def make_client(tmp_path):
    settings = Settings(
        host="127.0.0.1",
        port=3000,
        port_range=PORT_RANGE,
        chunk_size=10,
        registry_path=tmp_path / "registry.yaml",
        config_path=tmp_path / "port_keeper.yaml",
    )
    return TestClient(create_app(settings))


def write_registry(tmp_path, clients=None):
    (tmp_path / "registry.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 2,
                "services": [],
                "credentials": {
                    "g/dev/api": {"identity_key": "ik-api"},
                    "g/dev/voice": {"identity_key": "ik-voice"},
                },
                "master": {"key": "mk-1"},
                **({"clients": clients} if clients else {}),
            }
        )
    )


def test_client_credential_is_context_sha256():
    h1 = clients_mod.client_credential("ana", "pw")
    assert h1 == hashlib.sha256(b"blue-secretary:1:ana:pw").hexdigest()
    # User and context are part of the preimage — no cross-user reuse.
    assert h1 != clients_mod.client_credential("bo", "pw")


def test_hash_verify_roundtrip():
    h1 = clients_mod.client_credential("ana", "pw")
    stored = clients_mod.hash_credential(h1)
    assert stored.startswith("scrypt$")
    assert clients_mod.verify_credential(stored, h1)
    assert not clients_mod.verify_credential(stored, "pw")
    assert not clients_mod.verify_credential(stored, h1 + "x")


def test_verify_rejects_malformed_entries():
    h1 = clients_mod.client_credential("ana", "pw")
    for bad in ("", "noscrypt", "scrypt$1$2$3$4$5", "other$a$b$c$d$e"):
        assert not clients_mod.verify_credential(bad, h1)


def test_verify_endpoint(tmp_path):
    h1 = clients_mod.client_credential("ana", "pw")
    write_registry(
        tmp_path,
        clients={"ana": {"hash": clients_mod.hash_credential(h1), "scopes": ["*"]}},
    )
    client = make_client(tmp_path)
    bearer = {"Authorization": "Bearer ik-api"}
    body = {"group": "g", "env": "dev", "role": "api", "user": "ana"}

    assert (
        client.post(
            "/clients/verify", json={**body, "credential": h1}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/clients/verify",
            json={**body, "credential": h1},
            headers=bearer,
        ).json()
        == {"ok": True}
    )
    for bad in ("pw", h1 + "x", ""):
        assert (
            client.post(
                "/clients/verify",
                json={**body, "credential": bad},
                headers=bearer,
            ).json()
            == {"ok": False}
        )
    assert (
        client.post(
            "/clients/verify",
            json={**body, "user": "ghost", "credential": h1},
            headers=bearer,
        ).json()
        == {"ok": False}
    )


def test_verify_respects_scopes(tmp_path):
    h1 = clients_mod.client_credential("ana", "pw")
    write_registry(
        tmp_path,
        clients={
            "ana": {
                "hash": clients_mod.hash_credential(h1),
                "scopes": ["g/dev/api"],
            }
        },
    )
    client = make_client(tmp_path)
    bearer = {"Authorization": "Bearer ik-api"}
    voice = {"Authorization": "Bearer ik-voice"}

    ok = {"group": "g", "env": "dev", "role": "api",
          "user": "ana", "credential": h1}
    assert client.post(
        "/clients/verify", json=ok, headers=bearer
    ).json() == {"ok": True}
    # Scope g/dev/api doesn't cover g/dev/voice — whoever asks, the
    # scope is evaluated against the requested service.
    assert client.post(
        "/clients/verify",
        json={**ok, "role": "voice"},
        headers=bearer,
    ).json() == {"ok": False}
    assert client.post(
        "/clients/verify", json={**ok, "role": "voice"}, headers=voice
    ).json() == {"ok": False}


def _registry(tmp_path):
    from port_keeper.registry import Registry
    from port_keeper.storage import Storage

    return Registry(
        Storage(tmp_path / "registry.yaml"), PORT_RANGE, chunk_size=10
    )


def test_registry_persists_and_never_stores_h1(tmp_path):
    h1 = clients_mod.client_credential("ana", "pw")
    write_registry(tmp_path)
    _registry(tmp_path).set_client(
        "ana", clients_mod.hash_credential(h1), None
    )
    text = (tmp_path / "registry.yaml").read_text()
    assert h1 not in text and "pw" not in text
    # Fresh load verifies the same credential.
    reg2 = _registry(tmp_path)
    assert reg2.verify_client("ana", h1, "g", "dev", "api")
    assert not reg2.verify_client("ana", "wrong", "g", "dev", "api")


def test_remove_client(tmp_path):
    h1 = clients_mod.client_credential("ana", "pw")
    write_registry(tmp_path)
    reg = _registry(tmp_path)
    reg.set_client("ana", clients_mod.hash_credential(h1), None)
    assert reg.remove_client("ana")
    assert not reg.remove_client("ana")
    assert not reg.verify_client("ana", h1, "g", "dev", "api")


def test_env_namespaced_clients(tmp_path):
    """`env/user` keys shadow the bare `user` key for callers in that
    env — one username, a different password per environment."""
    h1_dev = clients_mod.client_credential("ana", "dev-pw")
    h1_beta = clients_mod.client_credential("ana", "beta-pw")
    h1_global = clients_mod.client_credential("sam", "pw")
    write_registry(
        tmp_path,
        clients={
            "dev/ana": {"hash": clients_mod.hash_credential(h1_dev),
                        "scopes": ["*"]},
            "beta/ana": {"hash": clients_mod.hash_credential(h1_beta),
                         "scopes": ["*"]},
            "ana": {"hash": clients_mod.hash_credential(
                clients_mod.client_credential("ana", "shared")),
                    "scopes": ["*"]},
            "sam": {"hash": clients_mod.hash_credential(h1_global),
                    "scopes": ["*"]},
        },
    )
    reg = _registry(tmp_path)

    # Each env verifies its own password.
    assert reg.verify_client("ana", h1_dev, "g", "dev", "api")
    assert reg.verify_client("ana", h1_beta, "g", "beta", "api")
    # Cross-env credentials don't bleed.
    assert not reg.verify_client("ana", h1_beta, "g", "dev", "api")
    assert not reg.verify_client("ana", h1_dev, "g", "beta", "api")
    # An env with no namespaced entry falls back to the global user.
    assert reg.verify_client(
        "ana", clients_mod.client_credential("ana", "shared"),
        "g", "prod", "api",
    )
    # Global users work in every env.
    assert reg.verify_client("sam", h1_global, "g", "dev", "api")
    assert reg.verify_client("sam", h1_global, "g", "beta", "api")


def test_scope_patterns(tmp_path):
    h1 = clients_mod.client_credential("ana", "pw")
    write_registry(
        tmp_path,
        clients={
            "ana": {
                "hash": clients_mod.hash_credential(h1),
                "scopes": ["blue-secretary/*/*"],
            }
        },
    )
    client = make_client(tmp_path)
    bearer = {"Authorization": "Bearer ik-api"}
    ok = {"user": "ana", "credential": h1}
    assert client.post(
        "/clients/verify",
        json={**ok, "group": "blue-secretary", "env": "beta",
              "role": "voice-server"},
        headers=bearer,
    ).json() == {"ok": True}
    assert client.post(
        "/clients/verify",
        json={**ok, "group": "other", "env": "dev", "role": "api"},
        headers=bearer,
    ).json() == {"ok": False}
