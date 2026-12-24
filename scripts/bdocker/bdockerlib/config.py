"""Docker-first env configuration — seeding (stdlib, used by the
installer before the venv exists) and reading (PyYAML, venv only).

Seeding never overwrites: an existing file is the operator's, and drift
in it is reported by ``doctor`` with an exact remediation instead."""
from __future__ import annotations

import os
import platform
import pwd
from pathlib import Path

from . import paths

DOCKER_FIRST_TEMPLATE = """\
# {env} — Docker-first Blue Director environment (seeded by bdocker;
# never overwritten — edit freely). The director, the secretary's own
# sidecar (secagent) and runtime: docker workers run in containers;
# the voice server, STT, web client and Port Keeper stay on the
# host. Full schema: docs/agent_config.example.yaml.
agent:
  sessions:
    dir: .storage/conversations-v2
  secretary:
    runtime: docker            # director in blue-director-{env}
    backend: blue-agent
    agent: devin               # devin | claude
    user:
      name: secretary          # account created inside the container
      path: "{home}"  # ABSOLUTE, inside your home (bind mount)
      repo: "{home}"  # clone source; the home itself = self-sourced
                               # checkout (seeded from home-skel/ on first up)
      branch: "{env}"
      runtime: docker          # secagent in blue-secagent-{env}
  runner:
    agents: [devin, claude]
    projects_paths: []
bdocker:
  voice: auto                  # auto (macOS + reachable STT) | true | false
  web: true                    # host vite client
  sms: false                   # the env's Blue SMS Client container
  telegram: false              # the env's Blue Telegram Client container
# tailscale: 443               # Tailscale Serve https port — true = the
                               # default, false = unpublished;
                               # --ts-port/--no-tailscale override
# env_services: [sec, dr, dk, vo, web]   # optional: replaces the `env`
#                                        # service group — keys or aliases
#                                        # (incl. shared: stt, git, and)
"""

DOCKER_SINGLE_TEMPLATE = """\
# {env} — docker-single environment (seeded by bdocker; never
# overwritten — edit freely). The WHOLE env is one disposable fat
# container (blue-ds-{env}): bdocker owns the container lifecycle —
# `bdocker -e {env} up` builds/provisions/boots it, `down` removes it.
# The host launchers (blauncher/bdirector) refuse it. The inner env is
# a self-contained sandbox (echo ACP secretary, no secrets) — seed
# users/repos under docker_single, never production config. Full
# schema: docs/agent_config.example.yaml;
# docs/operations/docker-single-testbed.md.
agent:
  env_mode: docker-single
  docker_single:
    inner_users: single          # single | multi (host-multi inside)
    git: gitserver               # gitserver | local | shared
    # publish: 127.0.0.1:18022   # web client publication —
    #                            # absent: keeper blue-web-client record
    # secretary:                 # inner_users=multi seed — the
    #   name: "{env}-secretary"  # secretary account ({env} expands)
    #   path: "~/projects/{env}"
    #   repo: /root/src/secretary-home
    #   branch: "{env}"
    # users: []                  # inner agent users — same shape as
    #                            # docker/docker-single/users.yaml
"""

CONFIG_STUB = """\
# Voice + secretary base config (merged with agent_config.yaml).
# See docs/config.example.yaml and the README for keys.
device: null                # mic name; null = system default
recordings_dir: .storage/recordings  # home-relative, or absolute
"""

BDOCKER_DEFAULTS = {"voice": "auto", "web": True,
                    "sms": False, "telegram": False,
                    "tailscale": None}

DS_DEFAULTS = {"inner_users": "single", "git": "gitserver",
               "publish": "", "ssh_identity": "", "git_port": 0,
               "secretary": None, "users": None}
DS_KEYS = set(DS_DEFAULTS)


def default_home(env: str) -> Path:
    return paths.data_dir() / env


def render(env: str, home: Path) -> str:
    return DOCKER_FIRST_TEMPLATE.format(env=env, home=str(home))


def render_docker_single(env: str) -> str:
    return DOCKER_SINGLE_TEMPLATE.format(env=env)


def seed(env: str, home: Path | None = None,
         docker_single: bool = False) -> list[tuple[Path, bool]]:
    """Write <env>.agent_config.yaml (Docker-first, or docker-single
    when ``docker_single``) and <env>.config.yaml when absent.
    Returns [(path, created)]."""
    agent_cfg, voice_cfg = paths.env_config_files(env)
    agent_cfg.parent.mkdir(parents=True, exist_ok=True)
    if docker_single:
        agent_text = render_docker_single(env)
    else:
        agent_text = render(env, (home or default_home(env)).resolve())
    result = []
    for path, text in (
        (agent_cfg, agent_text),
        (voice_cfg, CONFIG_STUB),
    ):
        if path.exists() or path.is_symlink():
            result.append((path, False))
            continue
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text)
        os.replace(tmp, path)
        result.append((path, True))
    return result


def load(path: Path) -> dict | None:
    """Parsed YAML, None when absent; raises ValueError on bad YAML."""
    if not path.is_file():
        return None
    import yaml

    try:
        return yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"cannot parse {path}: {e}") from e


def _get(cfg: dict | None, *keys, default=None):
    cur = cfg or {}
    for k in keys:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k)
        if cur is None:
            return default
    return cur


def secretary_runtime(cfg) -> str:
    return (str(_get(cfg, "agent", "secretary", "runtime", default="")) or "host").strip()


def secagent_runtime(cfg) -> str:
    return (str(_get(cfg, "agent", "secretary", "user", "runtime", default="")) or "host").strip()


def secretary_user(cfg) -> dict:
    u = _get(cfg, "agent", "secretary", "user", default={})
    return u if isinstance(u, dict) else {}


def user_home(name: str) -> Path:
    """The named account's home from the passwd database — the ``~``
    anchor for agent_config ``path`` values (``~`` = the declared
    account's home, never the invoking user's — the ``_agent_rel``
    contract in bsec.users). Falls back to the platform default when
    the account isn't provisioned yet."""
    try:
        return Path(pwd.getpwnam(name).pw_dir)
    except KeyError:
        base = "/Users" if platform.system() == "Darwin" else "/home"
        return Path(base) / name


def resolve_user_path(name: str, path: str) -> Path:
    """A configured user ``path`` resolved to an absolute path —
    absolute entries pass through; ``~/…`` or a bare relative lands
    under the named account's home (``user_home``). An empty ``name``
    anchors ``~`` at the invoking user."""
    if Path(path).is_absolute():
        return Path(path)
    if str(path).startswith("~/"):
        rel = str(path)[2:]
    elif str(path) == "~":
        rel = ""
    else:
        rel = str(path)
    return (user_home(name) if name else Path.home()) / rel


def docker_workers(cfg) -> list[str]:
    users = _get(cfg, "agent", "runner", "agent_users", default={}) or {}
    if not isinstance(users, dict):
        return []
    return sorted(n for n, s in users.items()
                  if isinstance(s, dict) and s.get("runtime") == "docker")


def host_workers(cfg) -> list[str]:
    users = _get(cfg, "agent", "runner", "agent_users", default={}) or {}
    if not isinstance(users, dict):
        return []
    return sorted(n for n, s in users.items()
                  if not (isinstance(s, dict) and s.get("runtime") == "docker"))


def env_mode(cfg) -> str:
    """``agent.env_mode`` — the env's declared shape. Absent ("") =
    today's auto-detection (docker-first when runtimes say so);
    ``docker-single`` = the whole env is one fat container owned by
    bdocker (docs/operations/docker-single-testbed.md)."""
    return str(_get(cfg, "agent", "env_mode", default="") or "").strip()


def docker_single_options(cfg) -> dict:
    """Normalized ``agent.docker_single`` block (validated — raises
    ValueError on a bad lane). ``inner_users`` (single|multi) picks the
    inner account model; ``git`` (gitserver|local|shared) picks the
    inner canonical store; ``publish`` is the host web publication
    (HOST:PORT or PORT, empty = keeper record); ``secretary``/``users``
    are the multi-lane account seed."""
    block = _get(cfg, "agent", "docker_single", default={}) or {}
    if not isinstance(block, dict):
        raise ValueError("agent.docker_single must be a mapping")
    unknown = sorted(set(block) - DS_KEYS)
    if unknown:
        raise ValueError(
            f"agent.docker_single: unknown keys {', '.join(unknown)} "
            f"(known: {', '.join(sorted(DS_KEYS))})")
    opts = dict(DS_DEFAULTS)
    opts.update({k: v for k, v in block.items() if k in DS_KEYS})
    opts["inner_users"] = str(opts["inner_users"] or "single").strip()
    if opts["inner_users"] not in ("single", "multi"):
        raise ValueError(
            f"agent.docker_single.inner_users: expected single|multi, "
            f"got {opts['inner_users']!r}")
    opts["git"] = str(opts["git"] or "gitserver").strip()
    if opts["git"] not in ("gitserver", "local", "shared"):
        raise ValueError(
            f"agent.docker_single.git: expected gitserver|local|shared, "
            f"got {opts['git']!r}")
    pub = str(opts["publish"] or "").strip()
    if pub:
        host, sep, port = pub.rpartition(":")
        if not sep:
            host, port = "127.0.0.1", pub
        if not port.isdigit() or not 0 < int(port) < 65536:
            raise ValueError(
                f"agent.docker_single.publish: expected HOST:PORT or "
                f"PORT, got {pub!r}")
        opts["publish"] = f"{host}:{port}"
    if opts["git"] == "shared":
        if not str(opts["ssh_identity"] or "").strip():
            raise ValueError(
                "agent.docker_single.git: shared needs ssh_identity — "
                "the private key enrolled on the host's store "
                "(bsec gitserver grant)")
    gp = opts.get("git_port") or 0
    try:
        opts["git_port"] = int(gp)
    except (TypeError, ValueError):
        raise ValueError(
            f"agent.docker_single.git_port: expected a port, got {gp!r}")
    if opts["git_port"] and not 0 < opts["git_port"] < 65536:
        raise ValueError(
            f"agent.docker_single.git_port out of range: {opts['git_port']}")
    return opts


def bdocker_options(cfg) -> dict:
    block = _get(cfg, "bdocker", default={}) or {}
    opts = dict(BDOCKER_DEFAULTS)
    if isinstance(block, dict):
        opts.update({k: v for k, v in block.items() if k in BDOCKER_DEFAULTS})
    return opts


def env_services(cfg) -> "list[str] | None":
    """The env's ``env_services`` — the config's own answer to "which
    services the `env` group token brings up" — resolved to service
    keys, or None when the key is absent. Root-level: both bdocker and
    the host launcher read it."""
    from . import services

    raw = _get(cfg, "env_services")
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not all(isinstance(t, str) for t in raw):
        raise ValueError("env_services must be a list of service names "
                         "(keys, aliases or roles)")
    return services.expand_env_list(raw)


def voice_wanted(opts: dict, stt_available: bool) -> bool:
    v = opts.get("voice", "auto")
    if isinstance(v, bool):
        return v
    if str(v).lower() in ("true", "yes", "on", "1"):
        return True
    if str(v).lower() in ("false", "no", "off", "0"):
        return False
    return platform.system() == "Darwin" and stt_available
