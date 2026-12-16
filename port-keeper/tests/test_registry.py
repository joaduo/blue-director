import socket

import pytest
import yaml

from port_keeper.registry import AllocationError, PinConflictError, Registry
from port_keeper.storage import Storage

PORT_RANGE = (38000, 38049)  # 5 chunks of 10


def make_registry(tmp_path, port_range=PORT_RANGE, chunk_size=10):
    storage = Storage(tmp_path / "registry.yaml")
    storage.load()
    return Registry(storage, port_range, chunk_size)


def test_first_group_claims_first_chunk(tmp_path):
    reg = make_registry(tmp_path)
    rec = reg.register("blue-agent", "dev", "agent-server")
    assert rec.port == 38000
    assert rec.token is None


def test_roles_fill_the_same_chunk(tmp_path):
    reg = make_registry(tmp_path)
    ports = [
        reg.register("blue-agent", "dev", role).port
        for role in ("webclient", "voice-server", "agent-server")
    ]
    assert ports == [38000, 38001, 38002]


def test_different_env_gets_its_own_chunk(tmp_path):
    reg = make_registry(tmp_path)
    dev = reg.register("blue-agent", "dev", "api")
    beta = reg.register("blue-agent", "beta", "api")
    assert dev.port == 38000
    assert beta.port == 38010


def test_second_group_gets_next_chunk(tmp_path):
    reg = make_registry(tmp_path)
    a = reg.register("blue-agent", "dev", "api")
    b = reg.register("blue-secretary", "dev", "api")
    assert a.port == 38000
    assert b.port == 38010


def test_reregister_is_idempotent(tmp_path):
    reg = make_registry(tmp_path)
    first = reg.register("blue-agent", "dev", "api", want_token=True)
    second = reg.register("blue-agent", "dev", "api")
    assert second.port == first.port
    assert second.token == first.token


def test_want_token_issues_token_on_existing_record(tmp_path):
    reg = make_registry(tmp_path)
    plain = reg.register("blue-agent", "dev", "api")
    assert plain.token is None
    with_token = reg.register("blue-agent", "dev", "api", want_token=True)
    assert with_token.token is not None


def test_chunk_full_raises(tmp_path):
    reg = make_registry(tmp_path, port_range=(38000, 38009), chunk_size=2)
    reg.register("g", "dev", "r1")
    reg.register("g", "dev", "r2")
    with pytest.raises(AllocationError):
        reg.register("g", "dev", "r3")


def test_range_exhausted_raises(tmp_path):
    reg = make_registry(tmp_path, port_range=(38000, 38009), chunk_size=10)
    reg.register("g1", "dev", "api")
    with pytest.raises(AllocationError):
        reg.register("g2", "dev", "api")


def test_occupied_port_is_skipped(tmp_path):
    squatter = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    squatter.bind(("127.0.0.1", 38000))
    try:
        reg = make_registry(tmp_path)
        assert reg.register("g", "dev", "api").port == 38001
    finally:
        squatter.close()


def test_release_frees_the_port(tmp_path):
    reg = make_registry(tmp_path)
    reg.register("g1", "dev", "api")
    reg.register("g2", "dev", "api")
    assert reg.release("g1", "dev", "api") is True
    assert reg.release("g1", "dev", "api") is False
    # chunk 0 is free again -> next new group lands there
    assert reg.register("g3", "dev", "api").port == 38000


def test_concurrent_instances_do_not_double_allocate(tmp_path):
    # Two Storage+Registry pairs over one file simulate two CLI processes.
    path = tmp_path / "registry.yaml"
    reg_a = make_registry(tmp_path)
    storage_b = Storage(path)
    storage_b.load()
    reg_b = Registry(storage_b, PORT_RANGE, 10)

    reg_a.register("g", "dev", "r1")  # takes 38000
    # Without the reload inside the file lock, reg_b would also pick 38000.
    assert reg_b.register("g", "dev", "r2").port == 38001


def test_pin_assigns_exact_port(tmp_path):
    reg = make_registry(tmp_path)
    rec = reg.pin("g", "dev", "client", 5173)
    assert rec.port == 5173
    assert reg.register("g", "dev", "client").port == 5173


def test_pin_out_of_range_keeps_group_chunkless_until_needed(tmp_path):
    reg = make_registry(tmp_path)
    reg.pin("g", "dev", "client", 5173)  # outside 38000-38049
    # an in-range role still claims a fresh chunk for the group
    assert reg.register("g", "dev", "server").port == 38000


def test_pin_conflict_requires_force(tmp_path):
    reg = make_registry(tmp_path)
    reg.pin("g1", "dev", "api", 38500)
    with pytest.raises(PinConflictError):
        reg.pin("g2", "dev", "api", 38500)
    evicted = reg.pin("g2", "dev", "api", 38500, force=True)
    assert evicted.port == 38500
    assert reg.get("g1", "dev", "api") is None


def test_repin_updates_port_keeps_record(tmp_path):
    reg = make_registry(tmp_path)
    reg.pin("g", "dev", "api", 38500)
    again = reg.pin("g", "dev", "api", 38501)
    assert again.port == 38501
    assert len(reg.list()) == 1


def test_hand_edited_ports_are_respected(tmp_path):
    path = tmp_path / "registry.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "services": [
                    {"group": "g", "env": "dev", "role": "api", "port": 38007}
                ],
            }
        )
    )
    reg = make_registry(tmp_path)
    # 38007 pins g/dev to chunk 0; first free port in the chunk wins
    assert reg.register("g", "dev", "web").port == 38000


# -- scoped minters ----------------------------------------------------------


def test_master_can_mint_anything(tmp_path):
    reg = make_registry(tmp_path)
    assert reg.can_mint("master", "g", "dev", "r")
    assert reg.can_mint("master", "any", "env", "role")


def test_unknown_caller_cannot_mint(tmp_path):
    reg = make_registry(tmp_path)
    assert not reg.can_mint("g/dev/x", "g", "dev", "r")
    assert not reg.can_mint(None, "g", "dev", "r")


def test_scoped_minter_mints_only_inside_scope(tmp_path):
    reg = make_registry(tmp_path)
    assert reg.add_mint_grant("blue-secretary/dev/launcher", "blue-secretary/dev/*")
    # In-scope: any role inside blue-secretary/dev.
    assert reg.can_mint(
        "blue-secretary/dev/launcher", "blue-secretary", "dev", "agent-server"
    )
    assert reg.can_mint(
        "blue-secretary/dev/launcher", "blue-secretary", "dev", "api"
    )
    # Out of scope: other envs, other groups, and the minter's own
    # registry siblings are all rejected.
    for g, e, r in (
        ("blue-secretary", "test", "agent-server"),
        ("blue-secretary", "prod", "agent-server"),
        ("other-group", "dev", "agent-server"),
        ("blue-secretary", "dev2", "r"),
    ):
        assert not reg.can_mint("blue-secretary/dev/launcher", g, e, r)


def test_mint_scope_exact_and_wildcard_components(tmp_path):
    reg = make_registry(tmp_path)
    reg.add_mint_grant("g/e/launcher", "g/e/r")
    assert reg.can_mint("g/e/launcher", "g", "e", "r")
    assert not reg.can_mint("g/e/launcher", "g", "e", "other")


def test_add_mint_grant_idempotent_and_persisted(tmp_path):
    reg = make_registry(tmp_path)
    assert reg.add_mint_grant("g/e/l", "g/e/*")
    assert not reg.add_mint_grant("g/e/l", "g/e/*")
    # Survives a reload from a fresh Storage.
    reg2 = make_registry(tmp_path)
    assert reg2.can_mint("g/e/l", "g", "e", "r")


def test_scope_matches_requires_three_components(tmp_path):
    reg = make_registry(tmp_path)
    # A malformed scope in a hand-edited registry never matches.
    reg.storage.minters["g/e/l"] = ["g/*", "g/e/r/extra", ""]
    assert not reg.can_mint("g/e/l", "g", "e", "r")
    assert not reg.can_mint("g/e/l", "g", "e2", "r")


def test_wildcard_secret_grant(tmp_path):
    """``g/e/r:*`` covers every named secret, never the access token."""
    reg = make_registry(tmp_path)
    assert reg.add_grant("g/dev/a", "g/shared/a:*")
    assert reg.authorized("g/dev/a", "g", "shared", "a", "ANY_KEY")
    assert reg.authorized("g/dev/a", "g", "shared", "a", "OTHER")
    assert not reg.authorized("g/dev/a", "g", "shared", "a")
    assert not reg.authorized("g/dev/a", "g", "shared", "b", "ANY_KEY")
    assert not reg.authorized("g/dev/b", "g", "shared", "a", "ANY_KEY")
