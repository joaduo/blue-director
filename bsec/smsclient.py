"""bsec smsclient — the per-environment Blue SMS Client.

Blue SMS Client (``blue-sms/client/``) is env-scope like the
director, not shared infra: one client per environment
(``blue-sms-<env>`` in its own compose project), one keeper record
per environment — ``blue-secretary/<env>/blue-sms-client``, which
carries the app's listen port. The port publishes on ``127.0.0.1``
only — the server phone reaches it over USB through the `bsec
android` adb-reverse supervisor (``adb reverse tcp:PHONE tcp:P`` →
the app dials ``127.0.0.1:PHONE`` on the device), never over the LAN. The client container
is standalone: it reaches the
director through the host gateway
(``host.docker.internal:<keeper port>``), whatever daemon or mode
the director runs in.

``bsec smsclient up --env <env>`` is an idempotent reconcile AND the
opt-in: it seeds ``~/.config/blue-secretary/<env>.sms-client.yaml``
from the repo example on first run (migrating the legacy shared
``sms-client.yaml`` / ``sms-gateway.yaml``), registers the env's
keeper port, resolves the wiring from Port Keeper — the env
director's URL (``host.docker.internal:<blue-director port>`` —
the same keeper port the director publishes, dockerized or
host-mode) and access token — then renders
the compose project. Everything the container needs is injected via
the project ``.env`` (never committed, never baked into the image).
run_blue_director calls it on launch for docker envs whose config
exists, so a manual ``down`` self-heals on the next bring-up; a
bare-metal env runs the client as a host window instead (the
``sms`` service key).

It also ensures the `bsec android` adb-reverse supervisor — the USB
path the SMS phone uses to reach the selected env's port (the app
dials the fixed phone-side port; the ``env:`` pin or sole registered
env picks which host port the reverse lands on). The supervisor is
shared: `smsclient down` does not stop it (`bsec android down` owns
that).
"""
from __future__ import annotations

from pathlib import Path

from . import android, docker
from .users import BsecError, _config_dir, _repo_root, _resolve_env, ok, say, sh, warn

IMAGE = "blue-sms-client"
KEEPER_ROLE = "blue-sms-client"
# NET_ALIAS removed — the client no longer joins a shared docker
# network; nothing addresses it by name.
CONTAINER_PORT = 8791
CONFIG_SUFFIX = "sms-client.yaml"
LEGACY_CONFIGS = ("sms-client.yaml", "sms-gateway.yaml")  # shared-era files
LEGACY_CONTAINERS = ("blue-sms-client", "blue-sms-gateway")  # shared-era containers
DIRECTOR_URL_ENV = "BLUE_SMS_DIRECTOR_URL"
DIRECTOR_TOKEN_ENV = "PKEEPER_TOKEN_BLUE_DIRECTOR"


def _container(env: str) -> str:
    return f"blue-sms-{env}"


def _project(env: str) -> str:
    return f"blue-sms-{env}"


# -- paths -----------------------------------------------------------------------


def _client_dir(env: str) -> Path:
    return docker._docker_dir() / f"smsclient-{env}"


def _config_file(env: str) -> Path:
    return _config_dir() / f"{env}.{CONFIG_SUFFIX}"


def _src_dir() -> Path:
    return _repo_root() / "blue-sms" / "client"


def _seed_config(env: str) -> Path:
    cfg = _config_file(env)
    if not cfg.exists():
        for legacy in LEGACY_CONFIGS:
            old = _config_dir() / legacy
            if old.is_file():
                cfg.write_text(old.read_text())
                ok(f"migrated {legacy} -> {cfg.name} — env wiring "
                   "(director, port) is injected now; config keeps "
                   "sender policy only")
                break
    if not cfg.exists():
        example = _src_dir() / "config.example.yaml"
        cfg.write_text(example.read_text())
        ok(f"seeded {cfg} — set the sender filters there")
    return cfg


# -- wiring ----------------------------------------------------------------------


def _resolve_wiring(env: str, cfg: dict | None) -> dict:
    """Everything the client needs, resolved via Port Keeper at
    bring-up — the launcher injects it; the process never touches the
    registry itself."""
    reader = docker._Reader(docker.GROUP, env)
    own = f"{docker.GROUP}/{env}/{KEEPER_ROLE}"
    # The grant makes the read work for launchers that are not the
    # registry owner (scoped-minter seed time and live fallback alike).
    docker._pk_grant(own, f"{docker.GROUP}/{env}/blue-director")
    gateway, _extra = docker._host_gateway()
    # The director — dockerized or host-mode — publishes its keeper
    # port on the host; the client always reaches it over the gateway
    # (no shared `blue-agent` network anymore).
    dport = docker._reserve_port(
        docker.GROUP, env, docker.DIRECTOR_ROLE, quiet=True
    )
    director_url = f"http://{gateway}:{dport}"
    return {
        DIRECTOR_URL_ENV: director_url,
        DIRECTOR_TOKEN_ENV: (
            reader.read("blue-director", as_role=KEEPER_ROLE) or ""
        ),
    }


# -- compose ---------------------------------------------------------------------


def render_compose(env: str) -> dict:
    """The env's own compose project — standalone (no shared network):
    it reaches the director through the host gateway
    (``host.docker.internal:<keeper port>``, works whether the
    director runs in this daemon, a foreign one, or on the host), and
    maps the host gateway on Linux via extra_hosts. The localhost
    publish is the only host exposure — the phone reaches it through
    `adb reverse` (the `bsec android` supervisor), not the LAN."""
    _gateway_host, extra_hosts = docker._host_gateway()
    svc = {
        "image": IMAGE,
        "container_name": _container(env),
        "restart": "unless-stopped",
        "volumes": ["${SMSCL_CONFIG}:/etc/blue-sms/config.yaml:ro"],
        "ports": [f"127.0.0.1:${{SMSCL_PORT}}:{CONTAINER_PORT}"],
        "environment": {
            DIRECTOR_URL_ENV: f"${{{DIRECTOR_URL_ENV}}}",
            DIRECTOR_TOKEN_ENV: f"${{{DIRECTOR_TOKEN_ENV}}}",
        },
    }
    if extra_hosts:
        svc["extra_hosts"] = list(extra_hosts)
    return {"services": {"client": svc}}


def _compose_up(env: str, port: int, config: Path, wiring: dict) -> None:
    scompose, senv = docker._write_project(
        _client_dir(env),
        render_compose(env),
        {"SMSCL_PORT": port, "SMSCL_CONFIG": config, **wiring},
    )
    senv.chmod(0o600)   # the .env carries the keeper-resolved token
    docker._compose(_project(env), "-f", str(scompose), "up", "-d",
                    env_file=senv)


# -- commands --------------------------------------------------------------------


def cmd_up(env: str | None = None, *, build: bool = False) -> None:
    """Bring the env's client up — the opt-in: seeds the env's config
    on first run, registers the env's keeper port, resolves the wiring
    and reconciles the compose project (building the image when
    missing or ``--build``)."""
    docker._require_docker(start_colima=True)
    env_name = _resolve_env(env) or "dev"
    for legacy in LEGACY_CONTAINERS:
        if docker._container_running(legacy):
            warn(
                f"the retired shared {legacy} container is still "
                f"running — remove it (docker rm -f {legacy}); it "
                f"shares nothing with {_container(env_name)} but both "
                "publish an app port"
            )
    config = _seed_config(env_name)
    if build or not docker._image_id(IMAGE):
        say(f"building {IMAGE} …")
        sh(["docker", "build", "-t", IMAGE, str(_src_dir())],
           capture=False)
        ok(f"image built: {IMAGE}")
    port = docker._reserve_port(
        docker.GROUP, env_name, KEEPER_ROLE, quiet=True
    )
    cfg = docker._load_agent_config(None, env_name)
    _compose_up(env_name, port, config, _resolve_wiring(env_name, cfg))
    ok(f"{_container(env_name)} up on 127.0.0.1:{port} "
       f"(phone reaches it via adb reverse, config: {config})")
    try:
        android.ensure_supervisor()
        ok("android adb-reverse supervisor running (bsec android status)")
    except BsecError as e:
        warn(f"android adb-reverse supervisor skipped: {e}")


def cmd_down(env: str | None = None) -> None:
    """Compose down the env's client project (also sweeps leftover
    shared-era containers). The adb-reverse supervisor stays — it is
    shared and other envs may consume it (`bsec android down` stops it)."""
    docker._require_docker()
    env_name = _resolve_env(env) or "dev"
    removed = []
    pdir = _client_dir(env_name)
    if (pdir / "compose.yaml").exists():
        docker._compose(
            _project(env_name),
            "-f", str(pdir / "compose.yaml"),
            "--env-file", str(pdir / ".env"),
            "down",
        )
    for name in (_container(env_name), *LEGACY_CONTAINERS):
        if docker._container_exists(name):
            docker._docker("rm", "-f", name)
            removed.append(name)
    if not removed:
        say("nothing to stop")
        return
    ok(f"removed: {', '.join(sorted(set(removed)))}")


def cmd_status(env: str | None = None) -> None:
    """Container, localhost port and config file at a glance."""
    docker._require_docker()
    env_name = _resolve_env(env) or "dev"
    name = _container(env_name)
    running = docker._container_running(name)
    port = docker._reserve_port(
        docker.GROUP, env_name, KEEPER_ROLE, quiet=True
    )
    say(f"env:       {env_name}")
    say(f"container: {'running' if running else 'down'} ({name})")
    say(f"port:      127.0.0.1:{port}")
    say(f"config:    {_config_file(env_name)}")
