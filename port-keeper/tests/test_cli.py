import yaml
from typer.testing import CliRunner

from port_keeper.cli import app

runner = CliRunner()
PORT_RANGE = (39200, 39209)


def make_config(tmp_path, groups=None):
    cfg = {
        "port_range": list(PORT_RANGE),
        "chunk_size": 10,
        "registry": str(tmp_path / "registry.yaml"),
    }
    if groups is not None:
        cfg["groups"] = groups
    path = tmp_path / "port_keeper.yaml"
    path.write_text(yaml.safe_dump(cfg))
    return path


def test_register_prints_json(tmp_path):
    cfg = make_config(tmp_path)
    r = runner.invoke(app, ["register", "g", "dev", "api", "--config", str(cfg)])
    assert r.exit_code == 0
    assert '"port": 39200' in r.stdout


def test_register_field_port(tmp_path):
    cfg = make_config(tmp_path)
    r = runner.invoke(
        app,
        ["register", "g", "dev", "api", "--field", "port", "--config", str(cfg)],
    )
    assert r.exit_code == 0
    assert r.stdout.strip() == "39200"


def test_register_field_token(tmp_path):
    cfg = make_config(tmp_path)
    r = runner.invoke(
        app,
        [
            "register", "g", "dev", "api",
            "--token", "--field", "token", "--config", str(cfg),
        ],
    )
    assert r.exit_code == 0
    assert len(r.stdout.strip()) > 20


def test_get_field_port(tmp_path):
    cfg = make_config(tmp_path)
    runner.invoke(app, ["register", "g", "dev", "api", "--config", str(cfg)])
    r = runner.invoke(
        app, ["get", "g", "dev", "api", "--field", "port", "--config", str(cfg)]
    )
    assert r.exit_code == 0
    assert r.stdout.strip() == "39200"


def test_get_missing_exits_1(tmp_path):
    cfg = make_config(tmp_path)
    r = runner.invoke(app, ["get", "g", "dev", "nope", "--config", str(cfg)])
    assert r.exit_code == 1


def test_launch_eval_lines(tmp_path):
    cfg = make_config(
        tmp_path,
        groups={
            "g": {
                "dev": {
                    "folder": "/x/proj",
                    "roles": ["api", "web"],
                }
            }
        },
    )
    r = runner.invoke(app, ["launch", "g", "dev", "--config", str(cfg)])
    assert r.exit_code == 0
    assert "FOLDER=/x/proj" in r.stdout
    assert "ROLES='api web'" in r.stdout or 'ROLES="api web"' in r.stdout


def test_launch_single_key(tmp_path):
    cfg = make_config(
        tmp_path, groups={"g": {"dev": {"folder": "/x/proj"}}}
    )
    r = runner.invoke(app, ["launch", "g", "dev", "folder", "--config", str(cfg)])
    assert r.exit_code == 0
    assert r.stdout.strip() == "/x/proj"


def test_pin_and_register_returns_pin(tmp_path):
    cfg = make_config(tmp_path)
    r = runner.invoke(app, ["pin", "g", "dev", "client", "5173", "--config", str(cfg)])
    assert r.exit_code == 0
    r = runner.invoke(
        app, ["register", "g", "dev", "client", "--field", "port", "--config", str(cfg)]
    )
    assert r.stdout.strip() == "5173"


def test_pin_conflict_exit_1(tmp_path):
    cfg = make_config(tmp_path)
    runner.invoke(app, ["pin", "g1", "dev", "api", "39500", "--config", str(cfg)])
    r = runner.invoke(app, ["pin", "g2", "dev", "api", "39500", "--config", str(cfg)])
    assert r.exit_code == 1
    r = runner.invoke(
        app, ["pin", "g2", "dev", "api", "39500", "--force", "--config", str(cfg)]
    )
    assert r.exit_code == 0


def test_launch_missing_profile_exits_1(tmp_path):
    cfg = make_config(tmp_path)
    r = runner.invoke(app, ["launch", "g", "dev", "--config", str(cfg)])
    assert r.exit_code == 1


def test_release_by_key(tmp_path):
    cfg = make_config(tmp_path)
    runner.invoke(app, ["register", "g/dev/api", "--config", str(cfg)])
    r = runner.invoke(app, ["release", "g/dev/api", "--config", str(cfg)])
    assert r.exit_code == 0
    assert "g/dev/api: released" in r.stdout
    r = runner.invoke(app, ["get", "g/dev/api", "--config", str(cfg)])
    assert r.exit_code == 1


def test_release_three_args(tmp_path):
    cfg = make_config(tmp_path)
    runner.invoke(app, ["register", "g", "dev", "api", "--config", str(cfg)])
    r = runner.invoke(app, ["release", "g", "dev", "api", "--config", str(cfg)])
    assert r.exit_code == 0


def test_release_missing_exits_1(tmp_path):
    cfg = make_config(tmp_path)
    r = runner.invoke(app, ["release", "g/dev/nope", "--config", str(cfg)])
    assert r.exit_code == 1


def test_bad_identity_exits_2(tmp_path):
    cfg = make_config(tmp_path)
    for argv in (
        ["release", "g/dev"],
        ["release", "a/b/c/d"],
        ["release", "g//r"],
        ["get", "bad name/dev/api"],
        ["register", "g/dev/api", "extra"],
    ):
        r = runner.invoke(app, [*argv, "--config", str(cfg)])
        assert r.exit_code == 2, argv


def test_get_and_register_by_key(tmp_path):
    cfg = make_config(tmp_path)
    r = runner.invoke(
        app, ["register", "g/dev/api", "-f", "port", "--config", str(cfg)]
    )
    assert r.exit_code == 0
    port = r.stdout.strip()
    r = runner.invoke(app, ["get", "g/dev/api", "-f", "port", "--config", str(cfg)])
    assert r.stdout.strip() == port


def test_pin_by_key(tmp_path):
    cfg = make_config(tmp_path)
    r = runner.invoke(
        app, ["pin", "g/dev/client", "5173", "--config", str(cfg)]
    )
    assert r.exit_code == 0
    r = runner.invoke(
        app, ["get", "g/dev/client", "-f", "port", "--config", str(cfg)]
    )
    assert r.stdout.strip() == "5173"


def test_pin_bad_port_exits_2(tmp_path):
    cfg = make_config(tmp_path)
    r = runner.invoke(
        app, ["pin", "g/dev/api", "notaport", "--config", str(cfg)]
    )
    assert r.exit_code == 2


def test_launch_by_key(tmp_path):
    cfg = make_config(
        tmp_path, groups={"g": {"dev": {"folder": "/x/proj"}}}
    )
    r = runner.invoke(app, ["launch", "g/dev", "--config", str(cfg)])
    assert r.exit_code == 0
    assert "FOLDER=/x/proj" in r.stdout
    r = runner.invoke(app, ["launch", "g/dev/folder", "--config", str(cfg)])
    assert r.stdout.strip() == "/x/proj"


def test_get_falls_back_to_server_when_registry_missing(tmp_path, monkeypatch):
    """Registry file absent/unreadable (agent users) -> daemon query."""
    from port_keeper.client import ServiceInfo

    cfg = make_config(tmp_path)  # registry.yaml never created
    calls = {}

    def fake_resolve(group, env, role, **kw):
        calls.update(kw)
        return ServiceInfo(
            group=group, env=env, role=role, port=8766, token=None
        )

    monkeypatch.setattr("port_keeper.cli.client_resolve", fake_resolve)
    r = runner.invoke(
        app, ["get", "g", "dev", "api", "-f", "port", "--config", str(cfg)]
    )
    assert r.exit_code == 0
    assert r.stdout.strip() == "8766"
    assert calls.get("mode") == "http"
    assert calls.get("wait") == 3.0


def test_get_server_fallback_uses_config_server_url(tmp_path, monkeypatch):
    """A `server_url` key in port_keeper.yaml feeds client.resolve."""
    from port_keeper.client import ServiceInfo

    cfg = make_config(tmp_path)
    text = cfg.read_text() + "server_url: http://127.0.0.1:3999\n"
    cfg.write_text(text)
    calls = {}

    def fake_resolve(group, env, role, **kw):
        calls.update(kw)
        return ServiceInfo(
            group=group, env=env, role=role, port=1, token=None
        )

    monkeypatch.setattr("port_keeper.cli.client_resolve", fake_resolve)
    r = runner.invoke(
        app, ["get", "g/dev/api", "-f", "port", "--config", str(cfg)]
    )
    assert r.exit_code == 0
    assert calls.get("server_url") == "http://127.0.0.1:3999"


# ----------------------------------------------------------------------
# Client mode — `server_url:` in port_keeper.yaml makes the daemon
# authoritative; every query goes over HTTP and file-owner commands
# are refused (a local registry.yaml is never read or written).
# ----------------------------------------------------------------------

def make_client_config(tmp_path):
    cfg = make_config(tmp_path)
    cfg.write_text(cfg.read_text() + "server_url: http://127.0.0.1:3999\n")
    return cfg


def test_client_mode_get_uses_daemon_despite_readable_registry(
    tmp_path, monkeypatch
):
    """Regression: a stale local registry.yaml must not shadow the
    daemon — client installs always resolve over HTTP."""
    from port_keeper.client import ServiceInfo

    owner_cfg = make_config(tmp_path)
    runner.invoke(
        app, ["register", "g", "dev", "api", "--config", str(owner_cfg)]
    )
    assert (tmp_path / "registry.yaml").exists()

    cfg = make_client_config(tmp_path)  # same registry path + server_url
    calls = {}

    def fake_resolve(group, env, role, **kw):
        calls.update(kw)
        return ServiceInfo(
            group=group, env=env, role=role, port=9999, token=None
        )

    monkeypatch.setattr("port_keeper.cli.client_resolve", fake_resolve)
    r = runner.invoke(
        app, ["get", "g", "dev", "api", "-f", "port", "--config", str(cfg)]
    )
    assert r.exit_code == 0
    assert r.stdout.strip() == "9999"  # daemon's port, not the file's
    assert calls.get("mode") == "http"
    assert calls.get("server_url") == "http://127.0.0.1:3999"


def test_client_mode_register_routes_http(tmp_path, monkeypatch):
    from port_keeper.client import ServiceInfo

    cfg = make_client_config(tmp_path)
    calls = {}

    def fake_register(group, env, role, **kw):
        calls.update(kw)
        return ServiceInfo(
            group=group, env=env, role=role, port=8123, token=None
        )

    monkeypatch.setattr("port_keeper.cli.client_register", fake_register)
    r = runner.invoke(
        app,
        ["register", "g", "dev", "api", "-f", "port", "--config", str(cfg)],
    )
    assert r.exit_code == 0
    assert r.stdout.strip() == "8123"
    assert calls.get("mode") == "http"
    assert calls.get("server_url") == "http://127.0.0.1:3999"
    assert calls.get("want_token") is False
    assert not (tmp_path / "registry.yaml").exists()


def test_client_mode_launch_routes_http(tmp_path, monkeypatch):
    cfg = make_client_config(tmp_path)
    calls = {}

    def fake_launch(group, env, **kw):
        calls.update(kw)
        return {"folder": "/remote/proj", "roles": ["api"]}

    monkeypatch.setattr("port_keeper.cli.client_launch", fake_launch)
    r = runner.invoke(
        app, ["launch", "g", "dev", "folder", "--config", str(cfg)]
    )
    assert r.exit_code == 0
    assert r.stdout.strip() == "/remote/proj"
    assert calls.get("server_url") == "http://127.0.0.1:3999"


def test_client_mode_list_identity_credential_route_http(
    tmp_path, monkeypatch
):
    cfg = make_client_config(tmp_path)

    monkeypatch.setattr(
        "port_keeper.cli.client_list_services",
        lambda **kw: [
            {"group": "g", "env": "dev", "role": "api", "port": 8123}
        ],
    )
    r = runner.invoke(app, ["list", "--config", str(cfg)])
    assert r.exit_code == 0
    assert "g/dev/api\tport 8123" in r.stdout

    monkeypatch.setattr(
        "port_keeper.cli.client_identity",
        lambda group, env, role, **kw: "IDKEY-123",
    )
    r = runner.invoke(
        app, ["identity", "g", "dev", "api", "--config", str(cfg)]
    )
    assert r.exit_code == 0
    assert r.stdout.strip() == "IDKEY-123"

    monkeypatch.setattr(
        "port_keeper.cli.client_credential",
        lambda group, env, role, name=None, **kw: "SEKRET",
    )
    r = runner.invoke(
        app, ["credential", "g", "dev", "api", "TOKEN", "--config", str(cfg)]
    )
    assert r.exit_code == 0
    assert r.stdout.strip() == "SEKRET"


def test_client_mode_owner_commands_refused(tmp_path):
    """File-owner commands must fail loudly — never write a parallel
    local registry."""
    cfg = make_client_config(tmp_path)
    for argv in (
        ["pin", "g", "dev", "api", "5173"],
        ["release", "g", "dev", "api"],
        ["grant", "g/dev/a", "g/dev/b"],
        ["minter", "g/dev/l", "g/dev/*"],
        ["master-key"],
        ["env", "reap"],
    ):
        r = runner.invoke(app, [*argv, "--config", str(cfg)])
        assert r.exit_code != 0, argv
        assert "client" in r.stderr.lower() or "server_url" in r.stderr, argv
    assert not (tmp_path / "registry.yaml").exists()


def test_client_mode_client_hash_still_works(tmp_path):
    """`client hash` is pure hashing — provisioning computes it anywhere."""
    cfg = make_client_config(tmp_path)
    r = runner.invoke(
        app,
        ["client", "hash", "e2e", "--config", str(cfg)],
        input="hunter2\n",
    )
    assert r.exit_code == 0, r.stderr
    assert len(r.stdout.strip()) == 64  # sha256 hex


def test_owner_mode_unchanged(tmp_path):
    """No server_url → direct registry access as before."""
    cfg = make_config(tmp_path)
    r = runner.invoke(
        app, ["register", "g", "dev", "api", "-f", "port", "--config", str(cfg)]
    )
    assert r.exit_code == 0
    assert r.stdout.strip() == "39200"
    assert (tmp_path / "registry.yaml").exists()


def test_minter_and_minters_commands(tmp_path):
    cfg = make_config(tmp_path)
    r = runner.invoke(
        app,
        [
            "minter",
            "blue-secretary/dev/launcher",
            "blue-secretary/dev/*",
            "--config",
            str(cfg),
        ],
    )
    assert r.exit_code == 0
    assert (
        "mint-granted: blue-secretary/dev/launcher → "
        "blue-secretary/dev/*" in r.stdout
    )
    # Idempotent second grant.
    r = runner.invoke(
        app,
        [
            "minter",
            "blue-secretary/dev/launcher",
            "blue-secretary/dev/*",
            "--config",
            str(cfg),
        ],
    )
    assert "already mint-granted" in r.stdout
    # `minters` lists the relation.
    r = runner.invoke(app, ["minters", "--config", str(cfg)])
    assert r.exit_code == 0
    assert (
        "blue-secretary/dev/launcher → blue-secretary/dev/*" in r.stdout
    )


def test_minter_rejects_bad_scope(tmp_path):
    cfg = make_config(tmp_path)
    for scope in ("g/e", "g/e/r/name", "g//r", "g/e/bad name!"):
        r = runner.invoke(
            app, ["minter", "g/e/l", scope, "--config", str(cfg)]
        )
        assert r.exit_code != 0, scope


def test_grant_accepts_wildcard_secret_target(tmp_path):
    cfg = make_config(tmp_path)
    r = runner.invoke(app, [
        "grant", "g/dev/a", "g/shared/a:*", "--config", str(cfg)])
    assert r.exit_code == 0, r.stdout
    assert "granted: g/dev/a → g/shared/a:*" in r.stdout
    r = runner.invoke(app, [
        "grant", "g/dev/a", "g/shared/a:BAD-NAME", "--config", str(cfg)])
    assert r.exit_code != 0


def test_secret_set_interactive_prompt(tmp_path):
    """-i reads the secret via a prompt; without a TTY (tests, pipes)
    that degrades to one stdin line — same storage path either way."""
    cfg = make_config(tmp_path)
    r = runner.invoke(
        app,
        [
            "secret", "set", "g/dev/api", "API_KEY",
            "-i", "--config", str(cfg),
        ],
        input="s3cr3t-value\n",
    )
    assert r.exit_code == 0, r.stderr
    assert "g/dev/api:API_KEY: created" in r.stdout
    assert "s3cr3t-value" not in r.stdout  # never echoed back
    r = runner.invoke(
        app, ["secret", "get", "g/dev/api", "API_KEY", "--config", str(cfg)]
    )
    assert r.exit_code == 0
    assert r.stdout.strip() == "s3cr3t-value"


def test_secret_interactive_flag_validation(tmp_path):
    cfg = make_config(tmp_path)
    # -i cannot be combined with a literal VALUE.
    r = runner.invoke(
        app,
        [
            "secret", "set", "g/dev/api", "K", "literal",
            "--interactive", "--config", str(cfg),
        ],
    )
    assert r.exit_code == 2
    # -i is meaningless for `get`.
    r = runner.invoke(
        app,
        ["secret", "get", "g/dev/api", "K", "-i", "--config", str(cfg)],
    )
    assert r.exit_code == 2
    # -i with an empty answer is still an empty secret.
    r = runner.invoke(
        app,
        ["secret", "set", "g/dev/api", "K", "-i", "--config", str(cfg)],
        input="\n",
    )
    assert r.exit_code == 2


def test_grant_with_write_actions(tmp_path):
    cfg = make_config(tmp_path)
    r = runner.invoke(app, [
        "grant", "g/dev/director", "g/dev/*:*",
        "-a", "create", "-a", "update", "-a", "delete",
        "--config", str(cfg)])
    assert r.exit_code == 0, r.stdout
    assert "granted: g/dev/director → g/dev/*:*" in r.stdout
    r = runner.invoke(app, ["grants", "--config", str(cfg)])
    assert "g/dev/director → g/dev/*:*  [create,delete,update]" in r.stdout


def test_grant_rejects_bad_action(tmp_path):
    cfg = make_config(tmp_path)
    r = runner.invoke(app, [
        "grant", "g/dev/a", "g/dev/b:*",
        "--action", "frobnicate", "--config", str(cfg)])
    assert r.exit_code != 0


def test_secret_del(tmp_path):
    cfg = make_config(tmp_path)
    runner.invoke(app, [
        "secret", "set", "g/dev/api", "K", "v", "--config", str(cfg)])
    r = runner.invoke(
        app, ["secret", "del", "g/dev/api", "K", "--config", str(cfg)]
    )
    assert r.exit_code == 0
    assert "g/dev/api:K: deleted" in r.stdout
    r = runner.invoke(
        app, ["secret", "del", "g/dev/api", "K", "--config", str(cfg)]
    )
    assert r.exit_code == 1
    assert "not set" in r.stderr
