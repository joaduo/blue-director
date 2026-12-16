"""bsec telegram — the per-environment Blue Telegram Client container.

Blue Telegram Client (``blue-telegram/client/``) is env-scope like
blue-director, not shared infra: one bot per environment
(``blue-telegram-<env>`` in its own compose project), one bot token
per environment on the keeper role
``blue-secretary/<env>/blue-telegram-client`` — that record's only
payload is the ``TELEGRAM_BOT_TOKEN`` named secret (the client
long-polls; nothing listens on the "port").

``bsec telegram up --env <env>`` is an idempotent reconcile: seeds
``~/.config/blue-secretary/<env>.telegram-client.yaml`` from the repo
example on first run, registers the env's keeper role, resolves the
whole wiring from Port Keeper — the bot token, the env director's URL
(``host.docker.internal:<blue-director port>`` — the same keeper
port the director publishes, dockerized or host-mode; the client
container is standalone and joins no shared network) and access
token, the shared STT service's URL + access
token — then renders the compose project. Everything the container
needs is injected via the project ``.env`` (never committed, never
baked into the image). With no bot token resolvable it seeds the
config, warns and skips — the env keeps it off until the secret
exists. run_blue_director/bdocker call it on launch for docker envs,
so a manual ``down`` self-heals on the next env bring-up.
"""
from __future__ import annotations

from pathlib import Path

from . import docker
from .users import _config_dir, _repo_root, _resolve_env, ok, say, sh, warn

IMAGE = "blue-telegram-client"
KEEPER_ROLE = "blue-telegram-client"
# NET_ALIAS removed — the client no longer joins a shared docker
# network; nothing addresses it by name.
CONTAINER_CONFIG = "/etc/blue-telegram/config.yaml"
CONTAINER_STATE = "/var/lib/blue-telegram"
TOKEN_ENV = "TELEGRAM_BOT_TOKEN"
DIRECTOR_URL_ENV = "BLUE_TELEGRAM_DIRECTOR_URL"
DIRECTOR_TOKEN_ENV = "PKEEPER_TOKEN_BLUE_DIRECTOR"
STT_URL_ENV = "BLUE_TELEGRAM_STT_URL"
STT_TOKEN_ENV = "PKEEPER_TOKEN_STT_SERVER"
LEGACY_CONTAINER = "blue-telegram-client"   # the retired shared one


def _container(env: str) -> str:
    return f"blue-telegram-{env}"


def _project(env: str) -> str:
    return f"blue-telegram-{env}"


# -- paths -----------------------------------------------------------------------


def _client_dir(env: str) -> Path:
    return docker._docker_dir() / f"telegramclient-{env}"


def _config_file(env: str) -> Path:
    return _config_dir() / f"{env}.telegram-client.yaml"


def _state_dir(env: str) -> Path:
    return _config_dir() / f"telegram-client-{env}"


def _src_dir() -> Path:
    return _repo_root() / "blue-telegram" / "client"


def _seed_config(env: str) -> Path:
    cfg = _config_file(env)
    if not cfg.exists():
        example = _src_dir() / "config.example.yaml"
        cfg.write_text(example.read_text())
        ok(f"seeded {cfg} — set allowed_chats there")
    return cfg


# -- wiring ----------------------------------------------------------------------


def _resolve_wiring(env: str, cfg: dict | None) -> dict:
    """Everything the client needs, resolved via Port Keeper at
    bring-up — the launcher injects it; the process never touches the
    registry itself."""
    reader = docker._Reader(docker.GROUP, env)
    own = f"{docker.GROUP}/{env}/{KEEPER_ROLE}"
    token = docker._seed_secret(
        docker.GROUP, env, KEEPER_ROLE, TOKEN_ENV, reader=reader
    )
    # Grants make the reads work for launchers that are not the
    # registry owner (scoped-minter seed time and live fallback alike).
    docker._pk_grant(own, f"{docker.GROUP}/{env}/blue-director")
    docker._pk_grant(own, f"{docker.GROUP}/shared/stt-server")
    gateway, _extra = docker._host_gateway()
    # The director — dockerized or host-mode — publishes its keeper
    # port on the host; the client always reaches it over the gateway
    # (no shared `blue-agent` network anymore).
    dport = docker._reserve_port(
        docker.GROUP, env, docker.DIRECTOR_ROLE, quiet=True
    )
    director_url = f"http://{gateway}:{dport}"
    stt_port = docker._reserve_port(
        docker.GROUP, "shared", "stt-server", quiet=True
    )
    return {
        TOKEN_ENV: token or "",
        DIRECTOR_URL_ENV: director_url,
        DIRECTOR_TOKEN_ENV: (
            reader.read("blue-director", as_role=KEEPER_ROLE) or ""
        ),
        STT_URL_ENV: f"http://{gateway}:{stt_port}",
        STT_TOKEN_ENV: (
            reader.read("stt-server", env="shared", as_role=KEEPER_ROLE)
            or ""
        ),
    }


# -- compose ---------------------------------------------------------------------


def render_compose(env: str) -> dict:
    """The env's own compose project — standalone (no shared network):
    it reaches the director and the shared STT through the host
    gateway (``host.docker.internal:<keeper port>``, works whether
    the director runs in this daemon, a foreign one, or on the host).
    Telegram is outbound long-polling: nothing to publish."""
    _gateway_host, extra_hosts = docker._host_gateway()
    svc = {
        "image": IMAGE,
        "container_name": _container(env),
        "restart": "unless-stopped",
        "volumes": [
            f"${{TG_CONFIG}}:{CONTAINER_CONFIG}:ro",
            f"${{TG_STATE}}:{CONTAINER_STATE}",
        ],
        "environment": {
            TOKEN_ENV: f"${{{TOKEN_ENV}}}",
            DIRECTOR_URL_ENV: f"${{{DIRECTOR_URL_ENV}}}",
            DIRECTOR_TOKEN_ENV: f"${{{DIRECTOR_TOKEN_ENV}}}",
            STT_URL_ENV: f"${{{STT_URL_ENV}}}",
            STT_TOKEN_ENV: f"${{{STT_TOKEN_ENV}}}",
        },
    }
    if extra_hosts:
        svc["extra_hosts"] = list(extra_hosts)
    return {"services": {"client": svc}}


def _compose_up(
    env: str, config: Path, state: Path, wiring: dict
) -> None:
    scompose, senv = docker._write_project(
        _client_dir(env),
        render_compose(env),
        {"TG_CONFIG": config, "TG_STATE": state, **wiring},
    )
    senv.chmod(0o600)   # the .env carries the keeper-resolved tokens
    docker._compose(_project(env), "-f", str(scompose), "up", "-d",
                    env_file=senv)


# -- commands --------------------------------------------------------------------


def cmd_up(env: str | None = None, *, build: bool = False) -> None:
    """Bring the env's client up: seed the config, register the env's
    keeper role, resolve the wiring and reconcile the compose project
    (building the image when missing or ``--build``). No bot token →
    seed + warn + skip before anything heavyweight — the service stays
    off until the secret exists."""
    docker._require_docker(start_colima=True)
    env_name = _resolve_env(env) or "dev"
    if docker._container_running(LEGACY_CONTAINER):
        warn(
            "the retired shared blue-telegram-client container is "
            "still running — remove it (docker rm -f "
            f"{LEGACY_CONTAINER}); it shares nothing with "
            f"{_container(env_name)} but both poll when the token "
            "matches"
        )
    config = _seed_config(env_name)
    docker._reserve_port(docker.GROUP, env_name, KEEPER_ROLE, quiet=True)
    cfg = docker._load_agent_config(None, env_name)
    wiring = _resolve_wiring(env_name, cfg)
    if not wiring[TOKEN_ENV]:
        warn(
            f"no {TOKEN_ENV} — store it as keeper secret "
            f"{docker.GROUP}/{env_name}/{KEEPER_ROLE} {TOKEN_ENV} "
            f"(port-keeper secret set …) or export it; "
            f"{_container(env_name)} skipped"
        )
        return
    if build or not docker._image_id(IMAGE):
        say(f"building {IMAGE} …")
        sh(["docker", "build", "-t", IMAGE, str(_src_dir())],
           capture=False)
        ok(f"image built: {IMAGE}")
    state = _state_dir(env_name)
    state.mkdir(parents=True, exist_ok=True)
    _compose_up(env_name, config, state, wiring)
    ok(f"{_container(env_name)} up (config: {config})")


def cmd_down(env: str | None = None) -> None:
    """Compose down the env's client project."""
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
    if docker._container_exists(_container(env_name)):
        docker._docker("rm", "-f", _container(env_name))
        removed.append(_container(env_name))
    if not removed:
        say("nothing to stop")
        return
    ok(f"removed: {', '.join(sorted(set(removed)))}")


def cmd_status(env: str | None = None) -> None:
    """Container, config file and token presence at a glance."""
    docker._require_docker()
    env_name = _resolve_env(env) or "dev"
    name = _container(env_name)
    running = docker._container_running(name)
    reader = docker._Reader(docker.GROUP, env_name)
    token = docker._seed_secret(
        docker.GROUP, env_name, KEEPER_ROLE, TOKEN_ENV, reader=reader
    )
    say(f"env:       {env_name}")
    say(f"container: {'running' if running else 'down'} ({name})")
    say(f"config:    {_config_file(env_name)}")
    say(f"state dir: {_state_dir(env_name)}")
    say(f"bot token: {'set' if token else 'MISSING'} ({TOKEN_ENV})")
