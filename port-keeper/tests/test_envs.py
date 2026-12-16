"""Ephemeral envs — keeper-named, env-scoped minter, TTL sweeper."""

import dataclasses
import time

import pytest
import yaml
from fastapi.testclient import TestClient

from port_keeper.app import create_app
from port_keeper.registry import EnvLimitError, Registry
from port_keeper.settings import (
    ConfigError,
    EphemeralSettings,
    Settings,
    load_settings,
)
from port_keeper.storage import Storage

PORT_RANGE = (39100, 39199)
G = "blue-secretary"  # keeper group (the built-in env template)


def make_settings(tmp_path, **eph):
    s = Settings(
        host="127.0.0.1",
        port=3000,
        port_range=PORT_RANGE,
        chunk_size=10,
        registry_path=tmp_path / "registry.yaml",
        config_path=tmp_path / "port_keeper.yaml",
    )
    if eph:
        s = dataclasses.replace(
            s, ephemeral=dataclasses.replace(s.ephemeral, **eph)
        )
    return s


def make_client(tmp_path, **eph):
    return TestClient(create_app(make_settings(tmp_path, **eph)))


def seed_shared(tmp_path):
    """Pre-existing dev/shared records + master key the envs must not
    disturb."""
    (tmp_path / "registry.yaml").write_text(yaml.safe_dump({
        "version": 2,
        "services": [
            {"group": G, "env": "shared", "role": "stt-server", "port": 39100},
            {"group": G, "env": "dev", "role": "voice-server", "port": 39110},
        ],
        "grants": {f"{G}/dev/voice-server": [f"{G}/shared/stt-server"]},
        "master": {"key": "mk"},
    }))


def test_create_env_allocates_block_minter_and_grants(tmp_path):
    seed_shared(tmp_path)
    client = make_client(tmp_path)
    res = client.post("/envs", json={"group": G})
    assert res.status_code == 200, res.text
    body = res.json()
    env = body["env"]
    assert env.startswith("dev-") and env not in ("dev", "beta")
    assert set(body["ports"]) == {
        "voice-server", "blue-director", "blue-agent",
        "blue-agent-secretary", "blue-web-client",
    }
    # One fresh chunk — never the shared/dev ones.
    assert all(39120 <= p < 39130 for p in body["ports"].values())
    assert body["minter"] == f"{G}/{env}/launcher"
    assert body["expires_at"] - body["created_at"] == 24 * 3600
    key = body["minter_key"]
    bearer = {"Authorization": f"Bearer {key}"}

    # The minter mints inside its env only.
    ok = client.post("/identity", headers=bearer,
                     json={"group": G, "env": env, "role": "voice-server"})
    assert ok.status_code == 200
    for other in (("shared", "stt-server"), ("dev", "voice-server"),
                  ("beta", "blue-director")):
        res = client.post("/identity", headers=bearer, json={
            "group": G, "env": other[0], "role": other[1]})
        assert res.status_code == 403, other

    # The env's voice server reads the shared STT token via the grant.
    voice_key = ok.json()["identity_key"]
    res = client.post(
        "/credentials",
        headers={"Authorization": f"Bearer {voice_key}"},
        json={"group": G, "env": "shared", "role": "stt-server"},
    )
    assert res.status_code == 200
    # ...and its own env's secretary token, but nothing of dev.
    vh = {"Authorization": f"Bearer {voice_key}"}
    assert client.post("/credentials", headers=vh, json={
        "group": G, "env": env, "role": "blue-director"}).status_code == 200
    assert client.post("/credentials", headers=vh, json={
        "group": G, "env": "dev", "role": "voice-server"}).status_code == 403

    # Listed without the key.
    listed = client.get("/envs").json()
    assert [e["env"] for e in listed] == [env]
    assert "minter_key" not in listed[0]


def test_unknown_group_has_no_template(tmp_path):
    res = make_client(tmp_path).post("/envs", json={"group": "nope"})
    assert res.status_code == 404


def test_ttl_is_clamped(tmp_path):
    client = make_client(tmp_path)
    body = client.post(
        "/envs", json={"group": G, "ttl_seconds": 10 ** 9}
    ).json()
    assert body["expires_at"] - body["created_at"] == 7 * 24 * 3600
    short = client.post("/envs", json={"group": G, "ttl_seconds": 120}).json()
    assert short["expires_at"] - short["created_at"] == 120
    assert client.post(
        "/envs", json={"group": G, "ttl_seconds": 5}
    ).status_code == 422


def test_env_cap(tmp_path):
    client = make_client(tmp_path, max_envs=2)
    assert client.post("/envs", json={"group": G}).status_code == 200
    assert client.post("/envs", json={"group": G}).status_code == 200
    assert client.post("/envs", json={"group": G}).status_code == 429


def test_two_envs_never_share_ports(tmp_path):
    client = make_client(tmp_path)
    a = client.post("/envs", json={"group": G}).json()
    b = client.post("/envs", json={"group": G}).json()
    assert a["env"] != b["env"]
    assert not set(a["ports"].values()) & set(b["ports"].values())


def test_release_requires_own_minter(tmp_path):
    seed_shared(tmp_path)
    client = make_client(tmp_path)
    a = client.post("/envs", json={"group": G}).json()
    b = client.post("/envs", json={"group": G}).json()
    path = f"/envs/{G}/{a['env']}"
    assert client.delete(path).status_code == 401
    assert client.delete(path, headers={
        "Authorization": f"Bearer {b['minter_key']}"}).status_code == 403
    res = client.delete(path, headers={
        "Authorization": f"Bearer {a['minter_key']}"})
    assert res.status_code == 200
    assert client.get(path).status_code == 404
    # The master may release any env.
    assert client.delete(f"/envs/{G}/{b['env']}", headers={
        "Authorization": "Bearer mk"}).status_code == 200

    data = yaml.safe_load((tmp_path / "registry.yaml").read_text())
    envs = {s["env"] for s in data["services"]}
    assert envs == {"shared", "dev"}
    assert "envs" not in data
    assert not any(a["env"] in k or b["env"] in k
                   for k in (data.get("credentials") or {}))
    assert "minters" not in data
    # Pre-existing grants survive; env grants are gone.
    assert data["grants"] == {
        f"{G}/dev/voice-server": [f"{G}/shared/stt-server"]
    }
    # A released minter key no longer authenticates.
    assert client.post("/identity", headers={
        "Authorization": f"Bearer {a['minter_key']}"},
        json={"group": G, "env": a["env"], "role": "voice-server"},
    ).status_code == 403


def test_release_refuses_non_ephemeral_env(tmp_path):
    seed_shared(tmp_path)
    client = make_client(tmp_path)
    assert client.delete(f"/envs/{G}/dev", headers={
        "Authorization": "Bearer mk"}).status_code == 404


def _registry(tmp_path):
    storage = Storage(tmp_path / "registry.yaml")
    storage.load()
    return Registry(storage, PORT_RANGE, 10)


def test_reap_expired(tmp_path):
    seed_shared(tmp_path)
    reg = _registry(tmp_path)
    tpl = make_settings(tmp_path).ephemeral.templates[G]
    old, _ = reg.create_env(G, "dev", tpl.roles, tpl.grants, 60, 8, now=1000)
    new, _ = reg.create_env(G, "dev", tpl.roles, tpl.grants, 3600, 8, now=1000)
    assert reg.reap_expired(now=1061) == [f"{G}/{old.env}"]
    assert reg.get_env(G, old.env) is None
    assert reg.get_env(G, new.env) is not None
    assert reg.env_ports(G, old.env) == {}


def test_create_reaps_before_counting_cap(tmp_path):
    reg = _registry(tmp_path)
    tpl = make_settings(tmp_path).ephemeral.templates[G]
    reg.create_env(G, "dev", tpl.roles, tpl.grants, 60, 1, now=1000)
    with pytest.raises(EnvLimitError):
        reg.create_env(G, "dev", tpl.roles, tpl.grants, 60, 1, now=1001)
    reg.create_env(G, "dev", tpl.roles, tpl.grants, 60, 1, now=2000)


def test_daemon_sweeper_reaps(tmp_path):
    settings = make_settings(tmp_path, sweep_interval=1)
    with TestClient(create_app(settings)) as client:
        reg = _registry(tmp_path)
        tpl = settings.ephemeral.templates[G]
        entry, _ = reg.create_env(
            G, "dev", tpl.roles, tpl.grants, 60, 8, now=int(time.time()) - 120
        )
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if client.get(f"/envs/{G}/{entry.env}").status_code == 404:
                break
            time.sleep(0.2)
        assert client.get(f"/envs/{G}/{entry.env}").status_code == 404


def test_config_templates(tmp_path):
    cfg = tmp_path / "port_keeper.yaml"
    cfg.write_text(yaml.safe_dump({"ephemeral": {
        "max_envs": 3,
        "templates": {"demo": {
            "prefix": "tmp", "roles": ["api", "web"],
            "grants": ["web api", ["api", "other/shared/db:PASSWORD"],
                       "web other/shared/web:*"],
            "default_ttl": 600, "max_ttl": 1200,
        }},
    }}))
    eph = load_settings(cfg).ephemeral
    assert eph.max_envs == 3
    assert set(eph.templates) == {"demo"}  # replaces the built-ins
    assert eph.templates["demo"].grants == (
        ("web", "api"), ("api", "other/shared/db:PASSWORD"),
        ("web", "other/shared/web:*"))
    assert isinstance(load_settings(tmp_path / "none.yaml").ephemeral,
                      EphemeralSettings)
    assert G in load_settings(tmp_path / "none.yaml").ephemeral.templates
    cfg.write_text(yaml.safe_dump({"ephemeral": {"templates": {"demo": {
        "roles": ["api"], "grants": ["web api"]}}}}))
    with pytest.raises(ConfigError):
        load_settings(cfg)


def test_env_reads_shared_secrets_via_wildcard_grant(tmp_path):
    """Each env role reads the canonical secrets on its `shared`
    mirror (`:*` grant) — never the shared role's access token, nor
    another role's shared secrets — and release drops the grants."""
    seed_shared(tmp_path)
    reg = _registry(tmp_path)
    reg.set_secret(G, "shared", "blue-agent", "DEVIN_API_KEY", "dk")
    reg.set_secret(G, "shared", "blue-director", "GEMINI_API_KEY", "gk")
    client = make_client(tmp_path)
    body = client.post("/envs", json={"group": G}).json()
    env = body["env"]
    minter = {"Authorization": f"Bearer {body['minter_key']}"}

    def bearer(role):
        key = client.post("/identity", headers=minter, json={
            "group": G, "env": env, "role": role}).json()["identity_key"]
        return {"Authorization": f"Bearer {key}"}

    def read(headers, role, name=None):
        payload = {"group": G, "env": "shared", "role": role}
        if name:
            payload["name"] = name
        return client.post("/credentials", headers=headers, json=payload)

    agent, secagent = bearer("blue-agent"), bearer("blue-agent-secretary")
    for h in (agent, secagent):
        res = read(h, "blue-agent", "DEVIN_API_KEY")
        assert res.status_code == 200 and res.json()["value"] == "dk"
        # Granted but unset → 404, not 403.
        assert read(h, "blue-agent", "ANTHROPIC_API_KEY").status_code == 404
        assert read(h, "blue-agent").status_code == 403  # no token
        assert read(h, "blue-director", "GEMINI_API_KEY").status_code == 403
    sec = bearer("blue-director")
    assert read(sec, "blue-director", "GEMINI_API_KEY").json()["value"] == "gk"
    assert read(sec, "blue-agent", "DEVIN_API_KEY").status_code == 403

    assert client.delete(f"/envs/{G}/{env}", headers=minter).status_code == 200
    data = yaml.safe_load((tmp_path / "registry.yaml").read_text())
    assert not any(f"/{env}/" in c for c in data.get("grants") or {})
    # The canonical copies survive the release.
    assert data["credentials"][f"{G}/shared/blue-agent"]["secrets"] == {
        "DEVIN_API_KEY": "dk"}
