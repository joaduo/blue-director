"""Verb-scoped write grants — the Blue Client → Director → keeper
secret write path. Grant entries carry an action set: bare strings
read as {read}; the {action, resource} mapping form hands out
create/update/delete verbs."""

import json

import pytest
import yaml
from fastapi.testclient import TestClient

from port_keeper.app import create_app
from port_keeper.models import parse_grant
from port_keeper.registry import (
    MASTER,
    GrantDeniedError,
    Registry,
    SecretExistsError,
    SecretMissingError,
)
from port_keeper.settings import Settings
from port_keeper.storage import Storage

PORT_RANGE = (39200, 39249)


def make_registry(tmp_path, seed=None):
    path = tmp_path / "registry.yaml"
    if seed is not None:
        path.write_text(yaml.safe_dump(seed))
    storage = Storage(path)
    storage.load()
    return Registry(storage, PORT_RANGE, 10)


def vault_seed():
    return {
        "version": 3,
        "services": [],
        "credentials": {
            "g/dev/api": {"identity_key": "ik-api"},
            "g/dev/voice": {"identity_key": "ik-voice"},
        },
        "master": {"key": "mk-1"},
    }


def make_client(tmp_path, seed=None):
    if seed is not None:
        (tmp_path / "registry.yaml").write_text(yaml.safe_dump(seed))
    settings = Settings(
        host="127.0.0.1",
        port=3000,
        port_range=PORT_RANGE,
        chunk_size=10,
        registry_path=tmp_path / "registry.yaml",
        config_path=tmp_path / "port_keeper.yaml",
    )
    return TestClient(create_app(settings))


# ----------------------------------------------------------------------
# parse_grant — the dual grant-entry format
# ----------------------------------------------------------------------


def test_parse_grant_bare_string_is_read():
    g = parse_grant("g/e/r")
    assert g.actions == frozenset({"read"})
    assert g.resource == "g/e/r"
    assert g.dump() == "g/e/r"  # read-only stays the legacy string


def test_parse_grant_mapping_form():
    g = parse_grant({"action": ["create", "update"], "resource": "g/e/*:*"})
    assert g.actions == frozenset({"create", "update"})
    assert g.resource == "g/e/*:*"
    assert g.dump() == {
        "action": ["create", "update"],
        "resource": "g/e/*:*",
    }


def test_parse_grant_read_only_mapping_dumps_back_to_string():
    g = parse_grant({"action": ["read"], "resource": "g/e/r:TOKEN"})
    assert g.dump() == "g/e/r:TOKEN"


@pytest.mark.parametrize(
    "raw",
    [
        42,
        {"resource": "g/e/r"},  # missing action
        {"action": ["frobnicate"], "resource": "g/e/r"},
        {"action": [], "resource": "g/e/r"},
        {"action": ["read"], "resource": 5},
        {"action": ["read"]},  # missing resource
    ],
)
def test_parse_grant_rejects_malformed(raw):
    with pytest.raises((ValueError, TypeError)):
        parse_grant(raw)


def test_parse_grant_string_action_normalizes():
    g = parse_grant({"action": "update", "resource": "g/e/r"})
    assert g.actions == frozenset({"update"})


# ----------------------------------------------------------------------
# Registry write ACL
# ----------------------------------------------------------------------


def test_write_requires_an_explicit_grant(tmp_path):
    """No implicit self-write — even the vault's owner role needs a
    grant; a compromised role can't clobber its own entry."""
    reg = make_registry(tmp_path, vault_seed())
    for caller in ("g/dev/api", "g/dev/voice", None):
        with pytest.raises(GrantDeniedError):
            reg.write_secret(caller, "g", "dev", "api", "K", "v")


def test_create_then_update_then_delete(tmp_path):
    reg = make_registry(tmp_path, vault_seed())
    reg.add_grant("g/dev/api", "g/dev/voice:*",
                  actions=("create", "update", "delete"))
    assert (
        reg.write_secret("g/dev/api", "g", "dev", "voice", "K1", "v1")
        == "created"
    )
    assert (
        reg.write_secret("g/dev/api", "g", "dev", "voice", "K1", "v2")
        == "updated"
    )
    assert reg.credential("g", "dev", "voice", "K1") == "v2"
    reg.delete_secret("g/dev/api", "g", "dev", "voice", "K1")
    assert reg.credential("g", "dev", "voice", "K1") is None
    with pytest.raises(SecretMissingError):
        reg.delete_secret("g/dev/api", "g", "dev", "voice", "K1")


def test_verbs_are_independent(tmp_path):
    """A create-only grant cannot update; update-only cannot create."""
    reg = make_registry(tmp_path, vault_seed())
    reg.add_grant("g/dev/api", "g/dev/voice:*", actions=("create",))
    reg.write_secret("g/dev/api", "g", "dev", "voice", "K", "v1")
    with pytest.raises(GrantDeniedError):
        reg.write_secret("g/dev/api", "g", "dev", "voice", "K", "v2")
    with pytest.raises(GrantDeniedError):
        reg.delete_secret("g/dev/api", "g", "dev", "voice", "K")


def test_mode_pins_the_verb(tmp_path):
    reg = make_registry(tmp_path, vault_seed())
    reg.add_grant("g/dev/api", "g/dev/voice:*",
                  actions=("create", "update"))
    reg.write_secret("g/dev/api", "g", "dev", "voice", "K", "v1")
    with pytest.raises(SecretExistsError):
        reg.write_secret(
            "g/dev/api", "g", "dev", "voice", "K", "v2", mode="create"
        )
    with pytest.raises(SecretMissingError):
        reg.write_secret(
            "g/dev/api", "g", "dev", "voice", "K2", "v", mode="update"
        )


def test_name_scoped_grant_covers_only_that_name(tmp_path):
    reg = make_registry(tmp_path, vault_seed())
    reg.add_grant("g/dev/api", "g/dev/voice:ALLOWED", actions=("update",))
    reg.set_secret("g", "dev", "voice", "ALLOWED", "v1")
    reg.write_secret("g/dev/api", "g", "dev", "voice", "ALLOWED", "v2")
    with pytest.raises(GrantDeniedError):
        reg.write_secret("g/dev/api", "g", "dev", "voice", "OTHER", "v")


def test_wildcard_components_in_write_resource(tmp_path):
    reg = make_registry(tmp_path, vault_seed())
    reg.add_grant("g/dev/api", "g/dev/*:*", actions=("create",))
    reg.write_secret("g/dev/api", "g", "dev", "voice", "K", "v")
    # `*` matches exactly one component — deeper/other envs unaffected.
    with pytest.raises(GrantDeniedError):
        reg.write_secret("g/dev/api", "g", "beta", "voice", "K", "v")


def test_master_writes_anything(tmp_path):
    reg = make_registry(tmp_path, vault_seed())
    assert (
        reg.write_secret(MASTER, "g", "dev", "voice", "K", "v") == "created"
    )
    reg.delete_secret(MASTER, "g", "dev", "voice", "K")


def test_read_grant_does_not_imply_write(tmp_path):
    reg = make_registry(tmp_path, vault_seed())
    reg.add_grant("g/dev/api", "g/dev/voice:*")  # legacy read grant
    assert reg.authorized("g/dev/api", "g", "dev", "voice", "K")
    with pytest.raises(GrantDeniedError):
        reg.write_secret("g/dev/api", "g", "dev", "voice", "K", "v")


def test_write_grant_does_not_imply_read(tmp_path):
    reg = make_registry(tmp_path, vault_seed())
    reg.add_grant("g/dev/api", "g/dev/voice:*", actions=("update",))
    assert not reg.authorized("g/dev/api", "g", "dev", "voice", "K")


# ----------------------------------------------------------------------
# Names listing + audit trail
# ----------------------------------------------------------------------


def test_can_inspect_and_secret_names(tmp_path):
    reg = make_registry(tmp_path, vault_seed())
    reg.set_secret("g", "dev", "voice", "B_KEY", "v")
    reg.set_secret("g", "dev", "voice", "A_KEY", "v")
    assert reg.secret_names("g", "dev", "voice") == ["A_KEY", "B_KEY"]
    # Self and master inspect; a granted caller too; strangers may not.
    assert reg.can_inspect("g/dev/voice", "g", "dev", "voice")
    assert reg.can_inspect(MASTER, "g", "dev", "voice")
    assert not reg.can_inspect("g/dev/api", "g", "dev", "voice")
    reg.add_grant("g/dev/api", "g/dev/voice:*", actions=("create",))
    assert reg.can_inspect("g/dev/api", "g", "dev", "voice")


def test_audit_records_writes_without_values(tmp_path):
    reg = make_registry(tmp_path, vault_seed())
    reg.add_grant("g/dev/api", "g/dev/voice:*",
                  actions=("create", "delete"))
    reg.write_secret("g/dev/api", "g", "dev", "voice", "K", "s3cr3t")
    reg.delete_secret("g/dev/api", "g", "dev", "voice", "K")
    lines = [
        json.loads(l)
        for l in reg.storage.audit_path.read_text().splitlines()
        if l.strip()
    ]
    assert [r["verb"] for r in lines] == ["created", "deleted"]
    assert all(r["actor"] == "g/dev/api" for r in lines)
    assert all(r["target"] == "g/dev/voice" and r["name"] == "K" for r in lines)
    assert "s3cr3t" not in reg.storage.audit_path.read_text()


def test_owner_writes_audit_as_owner(tmp_path):
    reg = make_registry(tmp_path, vault_seed())
    reg.set_secret("g", "dev", "voice", "K", "v")
    (record,) = [
        json.loads(l)
        for l in reg.storage.audit_path.read_text().splitlines()
    ]
    assert record["actor"] == "owner"


# ----------------------------------------------------------------------
# Storage round-trip — registry.yaml keeps both grant shapes
# ----------------------------------------------------------------------


def test_grants_round_trip_mixed_forms(tmp_path):
    reg = make_registry(tmp_path, vault_seed())
    reg.add_grant("g/dev/api", "g/dev/voice")  # read — bare string
    reg.add_grant(
        "g/dev/api", "g/dev/*:*", actions=("create", "update", "delete")
    )
    raw = yaml.safe_load((tmp_path / "registry.yaml").read_text())
    listed = raw["grants"]["g/dev/api"]
    assert listed[0] == "g/dev/voice"  # read-only stays a string
    assert listed[1] == {
        "action": ["create", "update", "delete"],  # GRANT_ACTIONS order
        "resource": "g/dev/*:*",
    }
    # And the file parses back to the same Grant objects.
    reg2 = make_registry(tmp_path)
    assert reg2.can_write("g/dev/api", "g", "dev", "voice", "K", "create")
    assert reg2.authorized("g/dev/api", "g", "dev", "voice")


def test_legacy_v2_registry_still_loads(tmp_path):
    """version 2 files with bare-string grants parse unchanged."""
    seed = vault_seed()
    seed["version"] = 2
    seed["grants"] = {"g/dev/api": ["g/dev/voice", "g/dev/voice:K"]}
    reg = make_registry(tmp_path, seed)
    assert reg.authorized("g/dev/api", "g", "dev", "voice")
    assert reg.authorized("g/dev/api", "g", "dev", "voice", "K")
    assert not reg.authorized("g/dev/api", "g", "dev", "voice", "OTHER")


# ----------------------------------------------------------------------
# HTTP surface — PUT/DELETE/GET with the caller's identity key
# ----------------------------------------------------------------------


def api_seed():
    seed = vault_seed()
    seed["grants"] = {
        "g/dev/api": [
            "g/dev/voice",  # token read — never a secret write
            {"action": ["create", "update"], "resource": "g/dev/voice:*"},
        ],
    }
    return seed


def test_secret_write_endpoint(tmp_path):
    client = make_client(tmp_path, api_seed())
    url = "/credentials/g/dev/voice/NEW_KEY"
    assert client.put(url, json={"value": "v"}).status_code == 401
    r = client.put(url, json={"value": "v1"},
                   headers={"Authorization": "Bearer ik-api"})
    assert r.status_code == 200
    assert r.json()["verb"] == "created"
    assert "v1" not in r.text  # the value never comes back
    r = client.put(url, json={"value": "v2"},
                   headers={"Authorization": "Bearer ik-api"})
    assert r.json()["verb"] == "updated"


def test_secret_write_mode_conflict_and_missing(tmp_path):
    client = make_client(tmp_path, api_seed())
    bearer = {"Authorization": "Bearer ik-api"}
    url = "/credentials/g/dev/voice/K"
    assert client.put(url, json={"value": "v", "mode": "update"},
                      headers=bearer).status_code == 404
    client.put(url, json={"value": "v"}, headers=bearer)
    assert client.put(url, json={"value": "v", "mode": "create"},
                      headers=bearer).status_code == 409


def test_secret_write_denied_without_verb_grant(tmp_path):
    client = make_client(tmp_path, api_seed())
    bearer = {"Authorization": "Bearer ik-api"}
    # The read grant on the bare resource never reaches named secrets
    # for writes either — and "delete" was never granted.
    client.put("/credentials/g/dev/voice/K", json={"value": "v"},
               headers=bearer)
    assert (
        client.delete("/credentials/g/dev/voice/K", headers=bearer)
        .status_code
        == 403
    )
    # A foreign identity has nothing at all.
    other = {"Authorization": "Bearer ik-voice"}
    assert (
        client.put("/credentials/g/dev/voice/K2", json={"value": "v"},
                   headers=other).status_code
        == 403
    )


def test_secret_delete_and_missing(tmp_path):
    seed = api_seed()
    seed["grants"]["g/dev/api"].append(
        {"action": ["delete"], "resource": "g/dev/voice:*"}
    )
    client = make_client(tmp_path, seed)
    bearer = {"Authorization": "Bearer ik-api"}
    client.put("/credentials/g/dev/voice/K", json={"value": "v"},
               headers=bearer)
    r = client.delete("/credentials/g/dev/voice/K", headers=bearer)
    assert r.status_code == 200 and r.json()["verb"] == "deleted"
    assert (
        client.delete("/credentials/g/dev/voice/K", headers=bearer)
        .status_code
        == 404
    )


def test_secret_names_endpoint(tmp_path):
    client = make_client(tmp_path, api_seed())
    bearer = {"Authorization": "Bearer ik-api"}
    client.put("/credentials/g/dev/voice/B_K", json={"value": "1"},
               headers=bearer)
    client.put("/credentials/g/dev/voice/A_K", json={"value": "2"},
               headers=bearer)
    r = client.get("/credentials/g/dev/voice/secrets", headers=bearer)
    assert r.status_code == 200
    assert r.json()["secrets"] == ["A_K", "B_K"]
    # No key → 401; the master sees all; a granted holder may inspect.
    assert client.get("/credentials/g/dev/voice/secrets").status_code == 401
    master = {"Authorization": "Bearer mk-1"}
    assert (
        client.get("/credentials/g/dev/voice/secrets", headers=master)
        .status_code
        == 200
    )
    # A role with no grant on the target is a stranger → 403 (voice
    # holds no grant on api).
    voice = {"Authorization": "Bearer ik-voice"}
    assert (
        client.get("/credentials/g/dev/api/secrets", headers=voice)
        .status_code
        == 403
    )


def test_written_secret_is_readable_via_normal_acl(tmp_path):
    """A written secret is just a vault entry — the target role reads
    it with its own key, and read-grant holders see it too."""
    client = make_client(tmp_path, api_seed())
    api = {"Authorization": "Bearer ik-api"}
    voice = {"Authorization": "Bearer ik-voice"}
    client.put("/credentials/g/dev/voice/TOKEN", json={"value": "tv"},
               headers=api)
    r = client.post("/credentials", headers=voice, json={
        "group": "g", "env": "dev", "role": "voice", "name": "TOKEN"})
    assert r.status_code == 200 and r.json()["value"] == "tv"


def test_env_template_seeds_director_write_grant(tmp_path):
    """`env create` resolves the template's dict grant — the env's
    blue-director may write any secret of any role in its own env,
    but never the shared mirror."""
    seed = vault_seed()
    seed["grants"] = {}
    reg = make_registry(tmp_path, seed)
    entry, key = reg.create_env(
        "blue-secretary",
        "dev",
        ("voice-server", "blue-director"),
        (
            ("voice-server", "blue-director"),
            (
                "blue-director",
                {"action": ["create", "update", "delete"],
                 "resource": "*:*"},
            ),
        ),
        ttl=3600,
        max_envs=4,
    )
    director = f"blue-secretary/{entry.env}/blue-director"
    assert (
        reg.write_secret(director, "blue-secretary", entry.env,
                         "voice-server", "K", "v")
        == "created"
    )
    with pytest.raises(GrantDeniedError):
        reg.write_secret(
            director, "blue-secretary", "shared", "voice-server", "K", "v"
        )
