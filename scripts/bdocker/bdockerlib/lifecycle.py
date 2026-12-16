"""Lifecycle orchestration — up / start / stop / restart / build / status /
logs / browser, all driven by the service table.

Composition, not duplication:

- Docker env services (director, secagent, workers) → ``bsec docker
  up|down`` (render + compose) plus plain ``docker start|stop|restart``
  for single containers.
- Shared Docker infrastructure → ``bsec gitserver up|down``; the env's
  SMS and Telegram clients → ``bsec smsclient|telegram up|down --env``
  (each its own per-env compose project — ``bsec docker up`` does not
  manage them).
- Host services (voice, web client, HUD, and — only when this user may
  own them — STT and Port Keeper) → the host window launcher
  (``scripts/blauncher``, the ``legacy_*`` helpers below) with an
  explicit service list. It is
  handed a *host-only config view* (``BSEC_AGENT_CONFIG`` → a stub with
  no docker runtimes / no isolated accounts) so it manages windows only
  and never touches containers — bdocker is the single owner of the
  Docker side.

Coexistence rules (non-owner users on a host-multi host): shared
services are probed by port + health, healthy ones are reused whoever
owns them, a missing one is started only when its port is free and it
is safe for this user to own, an occupied-but-unhealthy port fails
with a remediation, and stop/restart refuse anything another user owns.
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import sys
import time
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path

from . import config, envs, paths, probe, services, tailscale
from .envs import EnvSpec
from .keeper import Keeper, KeeperError
from .runner import Runner
from .services import BY_KEY

HOST_VIEW = """\
# bdocker host-only config view for env {env} — handed to the host
# window launcher (BSEC_AGENT_CONFIG) so it manages host windows only.
# Regenerated on every bdocker call; do not edit.
agent: {{}}
"""

# Roles whose ports the env registers (fixed/custom envs).
ENV_ROLES = ("voice-server", "blue-director", "blue-agent-secretary",
             "blue-web-client")


class StackError(RuntimeError):
    """Fatal, user-facing — message already carries the remediation."""


@dataclass
class Options:
    echo: bool = False
    reload: bool = False
    browser: bool = False
    stt_reuse_only: bool = False
    seed_grants: bool = True
    ts_port: str = ""
    supervisor: str = ""
    port_overrides: dict = field(default_factory=dict)  # service key -> port
    keeper_start_allowed: bool = True   # False for ephemeral envs
    tail: int = 200
    follow: bool = False
    health_timeout: float = 90.0
    # Host-window compat flags (bdirector surface) — forwarded to the
    # launcher's own options.
    sidecar: str = ""            # shared | private (host modes only)
    preview: bool = False        # client serves the built bundle
    kill_window: bool = False    # -k removes the window shell too
    pkeeper_reinstall: bool = False  # reinstall pk pkg+shim from the env's checkout


def say(msg: str) -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    print(f"bdocker: {msg}", file=sys.stderr, flush=True)


class Stack:
    def __init__(self, spec: EnvSpec, opts: Options | None = None, *,
                 runner: Runner | None = None, keeper: Keeper | None = None,
                 cfg: dict | None = None, repo: Path = paths.REPO,
                 probes=probe, sleep=time.sleep):
        self.spec = spec
        self.opts = opts or Options()
        self.runner = runner or Runner()
        self.keeper = keeper or Keeper()
        self.cfg = cfg if cfg is not None else (config.load(spec.agent_config) or {})
        self.repo = repo
        self.probe = probes
        self.sleep = sleep
        self.bopts = config.bdocker_options(self.cfg)
        # --echo is sticky for an env's lifetime: a later `-r dr` without
        # the flag must not silently swap the backend. `-k env` clears it.
        rec = envs.last_up(spec.name)
        if rec and rec.get("echo") and not self.opts.echo:
            self.opts.echo = True
            self.echo_inherited = True
        else:
            self.echo_inherited = False
        self._ports: dict | None = None
        self._stt_ok: bool | None = None
        self._explicit: set = set()   # services the user named by key/alias
        self._groups: set = set()     # group tokens of the last selection
        # env_services (agent_config.yaml root key): when set it
        # replaces the `env` group — the env's declared service set.
        self._env_set = config.env_services(self.cfg)
        self.voice_disabled_reason = ""
        # Read-only callers (status/doctor/logs/down) resolve keeper
        # records instead of registering them — inspecting an env never
        # creates keeper state.
        self.read_only = False

    # -- ports ---------------------------------------------------------------

    def ports(self) -> dict:
        """keeper role -> port, resolved once. Fixed/custom envs register
        their roles (idempotent); ephemeral envs use the keeper's
        allocation. -p overrides win."""
        if self._ports is not None:
            return self._ports
        p: dict = {}
        if self.read_only and not self.keeper.reachable():
            # Inspecting with the keeper down: only what we already know.
            p.update(self.spec.ports)
            p["port-keeper"] = self.keeper.port()
            for key, port in self.opts.port_overrides.items():
                if BY_KEY[key].role:
                    p[BY_KEY[key].role] = int(port)
            self._ports = p
            return p
        if self.spec.kind == "ephemeral":
            p.update(self.spec.ports)
        else:
            roles = [*ENV_ROLES, "blue-hud"]
            for role in roles:
                if self.read_only:
                    port = self.keeper.resolve(self.spec.name, role)
                    if port:
                        p[role] = port
                    continue
                try:
                    p[role] = self.keeper.register(self.spec.name, role)
                except KeeperError as e:
                    raise StackError(
                        f"{e}\n  remediation: start Port Keeper (bdocker -s pk "
                        "as its owner) or check PKEEPER_SERVER_URL") from e
        stt = self.keeper.resolve("shared", "stt-server")
        if stt is None and self.spec.kind != "ephemeral" \
                and not self.opts.stt_reuse_only and not self.read_only:
            try:
                stt = self.keeper.register("shared", "stt-server")
            except KeeperError:
                stt = None
        if stt:
            p["stt-server"] = stt
        p["port-keeper"] = self.keeper.port()
        for key, port in self.opts.port_overrides.items():
            role = BY_KEY[key].role
            if role:
                p[role] = int(port)
        self.spec.ports = {k: v for k, v in p.items() if k != "port-keeper"}
        self._ports = p
        return p

    def port(self, key: str) -> int:
        role = BY_KEY[key].role
        if not role:
            return 0
        if key == "gitserver":
            return self.keeper.resolve("shared", "blue-gitserver") or 0
        if key == "smsclient":
            return self.keeper.resolve(self.spec.name, "blue-sms-client") or 0
        if key == "telegram":
            # Long-polling bot: no published port — the keeper role
            # exists only to hold the TELEGRAM_BOT_TOKEN secret, so a
            # stale-port probe would flag a phantom expectation.
            return 0
        return int(self.ports().get(role) or 0)

    # -- participation -------------------------------------------------------

    def stt_available(self) -> bool:
        if self._stt_ok is None:
            port = int(self.ports().get("stt-server") or 0)
            healthy = bool(port) and self.probe.http_ok(port, "/health")
            startable = (bool(port) and not self.opts.stt_reuse_only
                         and platform.system() == "Darwin"
                         and not self.probe.port_in_use(port))
            self._stt_ok = healthy or startable
        return self._stt_ok

    def participates(self, key: str) -> bool:
        """Is the service part of this env's default `up` set?"""
        if self._env_set is not None:
            # env_services is the declared set — its members count as
            # explicit intent (hard prerequisite gates still apply
            # downstream and abort, never silently drop).
            if key in ("pkeeper", "gitserver"):
                return True
            if key == "stt":
                return "stt" in self._env_set or self.participates("voice")
            return key in self._env_set
        if key in ("pkeeper", "gitserver"):
            return True
        if key == "stt":
            return self.participates("voice")
        if key == "smsclient":
            return bool(self.bopts.get("sms"))
        if key == "telegram":
            return bool(self.bopts.get("telegram"))
        if key == "director":
            return config.secretary_runtime(self.cfg) == "docker"
        if key == "secagent":
            return config.secagent_runtime(self.cfg) == "docker"
        if key == "workers":
            return bool(self.worker_names())
        if key == "voice":
            if self.voice_disabled_reason:
                return False
            return config.voice_wanted(self.bopts, self.stt_available())
        if key == "client":
            return bool(self.bopts.get("web", True))
        if key == "hud":
            return bool(self.bopts.get("hud"))
        if key == "tail":
            return bool(self.opts.ts_port) and platform.system() != "Linux"
        return False

    def default_keys(self) -> list[str]:
        return [s.key for s in services.SERVICES if self.participates(s.key)]

    def expand(self, values) -> tuple[list[str], set[str]]:
        """Group-aware expansion — the `env` token resolves through the
        configured env_services when present."""
        return services.expand(values, env_keys=self._env_set)

    def select(self, values) -> list[str]:
        """Expand a LIST: explicitly named keys always count; group-derived
        keys only when they participate."""
        keys, self._groups = self.expand(values)
        self._explicit = services.explicit(values)
        named = self._explicit
        return [k for k in keys if k in named or self.participates(k)]

    # -- docker helpers -------------------------------------------------------

    def worker_names(self) -> list[str]:
        sec = config.secretary_user(self.cfg).get("name")
        return [u for u in config.docker_workers(self.cfg) if u != sec]

    def containers(self, key: str) -> list[str]:
        if key == "workers":
            return [f"blue-agent-{self.spec.name}-{u}" for u in self.worker_names()]
        name = services.container_name(key, self.spec.name)
        return [name] if name else []

    def container_state(self, name: str) -> str | None:
        """running | exited | created | ... ; None when absent."""
        return self.runner.out(
            ["docker", "inspect", "-f", "{{.State.Status}}", name]) or None

    def expected_container_port(self, key: str, name: str) -> int:
        if key == "workers":
            prefix = f"blue-agent-{self.spec.name}-"
            if not name.startswith(prefix):
                return 0
            user = name.removeprefix(prefix)
            return self.keeper.resolve(self.spec.name, f"blue-agent-{user}") or 0
        return self.port(key)

    def published_ports(self, name: str) -> set[int] | None:
        out = self.runner.out(["docker", "port", name])
        if out is None:
            return None
        ports = set()
        for line in out.splitlines():
            match = re.search(r":(\d+)\s*$", line)
            if match:
                ports.add(int(match.group(1)))
        return ports

    def stale_container_ports(self, keys) -> list[str]:
        stale = []
        for key in keys:
            for name in self.containers(key):
                if self.container_state(name) != "running":
                    continue
                expected = self.expected_container_port(key, name)
                if not expected:
                    continue
                published = self.published_ports(name)
                if published is not None and expected not in published:
                    stale.append(f"{name} publishes {sorted(published) or 'nothing'}, "
                                 f"keeper expects {expected}")
        return stale

    def container_owner(self, name: str) -> str:
        """'mine' when the compose project that created the container was
        rendered under this user's config dir, 'foreign' when elsewhere,
        'unknown' without the label (imperative/legacy container)."""
        wd = self.runner.out(["docker", "inspect", "-f",
                              '{{index .Config.Labels "com.docker.compose.project.working_dir"}}',
                              name])
        if not wd or wd == "<no value>":
            return "unknown"
        try:
            Path(wd).resolve().relative_to(paths.config_dir().resolve())
            return "mine"
        except ValueError:
            return "foreign"

    def docker_context(self) -> str:
        return self.runner.out(["docker", "context", "show"]) or "default"

    def require_docker(self) -> None:
        r = self.runner.run(["docker", "info", "--format", "{{.ServerVersion}}"],
                            mutating=False)
        if r.returncode != 0:
            hint = ("colima start (or open Docker Desktop); check `docker context show`"
                    if platform.system() == "Darwin" else
                    "start the docker service and make sure this user can reach the socket")
            raise StackError(f"docker daemon unreachable — {hint}")

    # -- subprocess plumbing --------------------------------------------------

    def child_env(self, *, host_view: bool = False) -> dict:
        envs.install_shim(self.repo, root=self.spec.shim_dir())
        extra = self.spec.subprocess_env()
        if host_view:
            extra["BSEC_AGENT_CONFIG"] = str(self.write_host_view())
        # The tailnet allow-lists a published env needs — same defaults
        # bdirector exports. They ride every child: the host windows
        # read them for vite/Origin checks and `bsec docker up` forwards
        # BLUE_DIRECTOR_ALLOW_ORIGIN into the director container.
        extra.update(tailscale.allow_env())
        return extra

    def write_host_view(self) -> Path:
        f = paths.state_dir() / f"{self.spec.name}.host-view.agent_config.yaml"
        f.parent.mkdir(parents=True, exist_ok=True)
        text = HOST_VIEW.format(env=self.spec.name)
        if self.cfg.get("env_services") is not None:
            import yaml
            text += yaml.safe_dump(
                {"env_services": self.cfg["env_services"]},
                default_flow_style=False)
        f.write_text(text)
        return f

    def bsec(self, *args: str, capture: bool = False) -> int:
        argv = [str(paths.bsec_bin(self.repo)), *args]
        return self.runner.run(argv, env=self.child_env(), capture=capture).returncode

    def legacy_argv(self, op: str, keys) -> list[str]:
        p = self.ports()
        pairs = [f"{envs.LEGACY_PORT_KEYS[r]}={port}" for r, port in p.items()
                 if r in envs.LEGACY_PORT_KEYS and port]
        argv = [str(paths.host_launcher(self.repo)), "-e", self.spec.name,
                "--home", str(self.spec.home), "-p", ",".join(pairs)]
        if self.opts.stt_reuse_only:
            argv.append("--stt-reuse-only")
        if not self.opts.seed_grants:
            argv.append("--no-seed-grants")
        if self.opts.reload:
            argv.append("--reload")
        if self.opts.preview:
            argv.append("--preview")
        if self.opts.kill_window:
            argv.append("--kill-window")
        if self.opts.pkeeper_reinstall:
            argv.append("--pkeeper-reinstall")
        if self.opts.ts_port:
            argv += ["--ts-port", self.opts.ts_port]
        if self.opts.supervisor:
            argv += ["--supervisor", self.opts.supervisor]
        if op == "-x":
            return argv + ["-x"]
        aliases = [BY_KEY[k].legacy for k in keys if BY_KEY[k].legacy] \
            if not isinstance(keys, str) else [keys]
        return argv + [op, ",".join(aliases)]

    def legacy(self, op: str, keys) -> int:
        if not isinstance(keys, str) and not keys:
            return 0
        argv = self.legacy_argv(op, keys)
        return self.runner.run(argv, env=self.child_env(host_view=True),
                               capture=False).returncode

    def wait_http(self, port: int, path: str, what: str) -> bool:
        if self.runner.dry_run:
            return True
        deadline = time.monotonic() + self.opts.health_timeout
        while True:
            if self.probe.http_ok(port, path):
                return True
            if time.monotonic() >= deadline:
                warn(f"{what}: no answer on 127.0.0.1:{port}{path} after "
                     f"{int(self.opts.health_timeout)}s")
                return False
            self.sleep(1)

    # -- shared services --------------------------------------------------------

    def ensure_keeper(self) -> int:
        port = self.keeper.port()
        if self.keeper.reachable():
            say(f"pkeeper   reuse  127.0.0.1:{port} ({self.probe.ownership(port)})")
            return 0
        if self.probe.port_in_use(port):
            raise StackError(
                f"Port Keeper port {port} is occupied but not answering — a "
                "foreign or wedged process holds it; ask its owner to restart "
                "it (lsof -nP -iTCP:%d -sTCP:LISTEN)" % port)
        owns_registry = (paths.home() / ".config" / "port-keeper").is_dir()
        if not (self.opts.keeper_start_allowed and owns_registry):
            raise StackError(
                f"Port Keeper unreachable on 127.0.0.1:{port} — it is a shared "
                "service; ask its owner to start it (or set PKEEPER_SERVER_URL)")
        say(f"pkeeper   start  127.0.0.1:{port}")
        rc = self.legacy("-s", ["pkeeper"])
        if rc == 0 and not self.runner.dry_run:
            for _ in range(20):
                if self.keeper.reachable():
                    return 0
                self.sleep(0.5)
            raise StackError("Port Keeper did not come up — see its screen window")
        return rc

    def ensure_stt(self) -> int:
        port = int(self.ports().get("stt-server") or 0)
        if port and self.probe.http_ok(port, "/health"):
            say(f"stt       reuse  127.0.0.1:{port} ({self.probe.ownership(port)})")
            return 0
        if not port or self.opts.stt_reuse_only or platform.system() != "Darwin":
            why = ("--stt-reuse-only and no healthy shared STT" if port
                   else "no shared stt-server record")
            if platform.system() != "Darwin" and port and not self.opts.stt_reuse_only:
                why = "STT needs MLX (macOS) and no healthy shared STT answers"
            self.voice_disabled_reason = why
            warn(f"stt: {why} — voice server skipped")
            return 0
        if self.probe.port_in_use(port):
            raise StackError(
                f"STT port {port} is occupied but /health does not answer — a "
                "foreign or wedged process holds it; ask its owner to restart "
                "the shared STT (never started twice)")
        say(f"stt       start  127.0.0.1:{port}")
        return self.legacy("-s", ["stt"])

    def ensure_gitserver(self) -> int:
        """The shared gitserver is an EXTERNAL service: detected only by
        keeper port + ssh probe (never docker inspect — it may live in a
        foreign daemon). As an env-up dependency it must already answer;
        only an explicit `-s git` bootstraps it from this checkout."""
        port = self.port("gitserver")
        if port and self.probe.ssh_banner(port):
            name = BY_KEY["gitserver"].container
            local = self.container_state(name)
            where = (f"local ({self.container_owner(name)})" if local
                     else "foreign/external")
            say(f"gitserver reuse  127.0.0.1:{port} ({where})")
            return 0
        # Bootstrap needs explicit intent: `-s git`, or the env declaring
        # gitserver in env_services (its members are intent).
        if "gitserver" not in self._explicit \
                and "gitserver" not in (self._env_set or ()):
            raise StackError(
                f"shared gitserver not reachable on keeper port "
                f"{port or 'unresolved'} — start it once as shared infra: "
                "`bsec gitserver up` in the infra owner's checkout, "
                f"then retry; `bdocker -e {self.spec.name} doctor` "
                "diagnoses keeper/port problems")
        if port and self.probe.port_in_use(port):
            raise StackError(
                f"gitserver keeper port 127.0.0.1:{port} is occupied by a "
                f"non-ssh listener ({self.probe.ownership(port)}) — free it "
                "or remap the blue-gitserver keeper role")
        say("gitserver start  blue-gitserver (shared infra — first env)")
        return self.bsec("gitserver", "up")

    def ensure_sms(self) -> int:
        """The env's own SMS client — ``bsec smsclient up --env`` is an
        idempotent reconcile that seeds the config + wiring."""
        name = services.container_name("smsclient", self.spec.name)
        if self.container_state(name) == "running":
            say(f"sms       reuse  {name} ({self.container_owner(name)})")
            return 0
        say(f"sms       start  {name}")
        return self.bsec("smsclient", "up", "--env", self.spec.name)

    def ensure_telegram(self) -> int:
        """The env's own client — ``bsec telegram up --env`` is an
        idempotent reconcile that seeds the config + wiring and skips
        cleanly when the env has no bot token."""
        name = services.container_name("telegram", self.spec.name)
        if self.container_state(name) == "running":
            say(f"telegram  reuse  {name} ({self.container_owner(name)})")
            return 0
        say(f"telegram  start  {name}")
        return self.bsec("telegram", "up", "--env", self.spec.name)

    def ensure_android(self) -> int:
        """The shared adb-reverse supervisor — `bsec android up` spawns
        it when absent (idempotent). adb is a hard prerequisite: a
        selected android service without platform-tools aborts with the
        install hint, it is never silently dropped."""
        if not shutil.which("adb"):
            raise StackError(
                "android: adb not found on PATH — install the Android "
                "platform-tools (brew install --cask android-platform-tools) "
                "or run blue-smart/scripts/setup_macos_dev_env.sh")
        say("android   start  adb-reverse supervisor (shared)")
        return self.bsec("android", "up")

    SHARED_START = {"pkeeper": "ensure_keeper", "stt": "ensure_stt",
                    "gitserver": "ensure_gitserver", "android": "ensure_android"}

    # -- env docker services ----------------------------------------------------

    def ensure_home(self) -> None:
        """Make the bind-mounted secretary home usable before `bsec docker
        up`. A remote/other ``repo`` is cloned by bsec into the empty dir;
        a self-sourced home (repo = the home itself, the seeded default)
        is minted from home-skel/ and gets its env ``branch`` ref, which
        bsec's secagent config validation requires."""
        home = self.spec.home
        if self.runner.dry_run:
            return
        home.mkdir(parents=True, exist_ok=True)
        user = config.secretary_user(self.cfg)
        repo, branch = user.get("repo"), user.get("branch")
        self_sourced = not repo or Path(str(repo)).expanduser().resolve() == home.resolve()
        if not self_sourced:
            return
        if not (home / ".git").exists():
            script = self.repo / "scripts" / "setup" / "create_secretary_home_repo.sh"
            r = self.runner.run([str(script), str(home)])
            if r.returncode != 0:
                raise StackError(f"could not seed secretary home {home}: {r.stderr.strip()}")
        if not branch:
            return
        git = ["git", "-C", str(home)]
        if self.runner.run([*git, "rev-parse", "--verify", "--quiet",
                            f"refs/heads/{branch}"], mutating=False).returncode == 0:
            return
        if self.runner.run([*git, "branch", str(branch)]).returncode != 0:
            raise StackError(
                f"secretary home {home} has no commit to branch '{branch}' from — "
                f"commit once (git -C {home} commit --allow-empty -m init; needs a git "
                "identity), then retry")
        say(f"created branch {branch} in {home}")

    def drifted(self, *, launch: bool = True) -> bool:
        """Config changed since the last successful up. ``launch`` also
        counts a requested backend switch (--echo) — start/restart paths
        only; status/doctor compare config alone."""
        rec = envs.last_up(self.spec.name)
        if rec is None:
            return False
        if rec.get("config_sha") != envs.config_fingerprint(self.spec):
            return True
        return launch and bool(rec.get("echo")) != self.opts.echo

    def docker_env_keys(self) -> list[str]:
        # The sms/telegram clients are env+docker but live outside
        # `bsec docker up`'s project — never restored/stopped by the
        # generic env path.
        return [s.key for s in services.SERVICES
                if s.scope == "env" and s.runtime == "docker"
                and s.key not in ("telegram", "smsclient")
                and self.participates(s.key)]

    def docker_up(self, keys, *, build: bool = False) -> int:
        self.ensure_home()
        args = ["docker", "up", "--env", self.spec.name, "--home", str(self.spec.home)]
        if self.opts.echo:
            args.append("--echo")
        if build:
            args.append("--build")
        # No --no-secagent: `bsec docker up` reconciles the whole env
        # project from config; a partial selection must never drop a
        # configured container.
        rc = self.bsec(*args)
        if rc != 0:
            warn("bsec docker up failed — see the output above; `bdocker "
                 f"-e {self.spec.name} doctor` checks config and drift")
        return rc

    def start_docker_env(self, keys) -> int:
        names = [n for k in keys for n in self.containers(k)]
        states = {n: self.container_state(n) for n in names}
        for k in keys:
            port = self.port(k)
            if port and all(states.get(n) != "running" for n in self.containers(k)) \
                    and self.probe.port_in_use(port):
                raise StackError(
                    f"{k}: keeper port 127.0.0.1:{port} is held by a non-container "
                    f"process (owner: {self.probe.ownership(port)}) — host and container "
                    f"would fight over it; stop it (host launcher: bdirector -{self.spec.name} -k "
                    f"{BY_KEY[k].alias}) then retry")
        if self.echo_inherited:
            say(f"echo backend kept from the last up (clear: bdocker -e {self.spec.name} -k env)")
        stale_ports = self.stale_container_ports(keys)
        if any(s is None for s in states.values()) or self.drifted() or stale_ports:
            if self.drifted() and any(s == "running" for s in states.values()):
                warn("config changed since the last up — running containers "
                     f"keep the old config; recreate with: bdocker -e {self.spec.name} -r env")
            for stale in stale_ports:
                say(f"port drift: {stale} — reconciling the compose render")
            rc = self.docker_up(keys)
        else:
            rc = 0
            for n, s in states.items():
                if s == "running":
                    say(f"{n}: running")
                    continue
                if self.runner.run(["docker", "start", n]).returncode != 0:
                    rc = 1
        if rc == 0 and "director" in keys:
            port = self.port("director")
            if port and not self.wait_http(port, "/health", "director"):
                rc = 1
        return rc

    def stop_docker_env(self, keys) -> int:
        configured = [k for k in ("secagent", "director", "workers") if self.participates(k)]
        if set(configured) <= set(keys):
            return self.bsec("docker", "down", "--env", self.spec.name)
        rc = 0
        for k in services.stop_order(keys):
            for n in self.containers(k):
                if self.container_state(n) == "running":
                    rc |= self.runner.run(["docker", "stop", n]).returncode
        return 1 if rc else 0

    def restart_docker_env(self, keys) -> int:
        stale_ports = self.stale_container_ports(keys)
        if self.drifted() or stale_ports:
            why = "config drift" if self.drifted() else "container port drift"
            say(f"{why} — recreating the env's containers")
            if self.bsec("docker", "down", "--env", self.spec.name) != 0:
                return 1
            # down removed every env container — restore all of them.
            return self.start_docker_env(services.ordered(
                set(keys) | set(self.docker_env_keys())))
        rc = 0
        missing = False
        for k in services.ordered(keys):
            for n in self.containers(k):
                if self.container_state(n) is None:
                    missing = True
                elif self.runner.run(["docker", "restart", n]).returncode != 0:
                    rc = 1
        if missing:
            rc |= self.docker_up(keys)
        if rc == 0 and "director" in keys:
            port = self.port("director")
            if port and not self.wait_http(port, "/health", "director"):
                rc = 1
        return rc

    def env_volumes(self) -> list[str]:
        """Named volumes of this env's compose project."""
        out = self.runner.out(["docker", "volume", "ls", "-q", "--filter",
                               f"label=com.docker.compose.project={self.spec.compose_project}"])
        return sorted(v for v in (out or "").split() if self.spec.name in v)

    # -- operations ----------------------------------------------------------------

    @staticmethod
    def _partition(keys):
        shared = [k for k in keys if BY_KEY[k].scope == "shared"]
        docker_env = [k for k in keys if BY_KEY[k].scope == "env"
                      and BY_KEY[k].runtime == "docker"]
        host_env = [k for k in keys if BY_KEY[k].scope == "env"
                    and BY_KEY[k].runtime == "host"]
        # The sms/telegram clients are env+docker but ride their own
        # compose projects — pull them out of the `bsec docker up` batch.
        clients = [k for k in docker_env if k in ("telegram", "smsclient")]
        docker_env = [k for k in docker_env if k not in ("telegram", "smsclient")]
        return shared, clients, docker_env, host_env

    def start(self, keys) -> int:
        """Start (or reuse) the selected services in dependency order:
        shared prerequisites → Docker env services → host env services."""
        keys = services.ordered(keys)
        shared, clients, docker_env, host_env = self._partition(keys)
        if any(BY_KEY[k].runtime == "docker" for k in keys):
            self.require_docker()
        rc = 0
        for k in shared:
            rc |= getattr(self, self.SHARED_START[k])()
            if rc:
                return 1
        if docker_env:
            if self.start_docker_env(docker_env) != 0:
                return 1
        for k in clients:
            rc |= getattr(self, f"ensure_{'sms' if k == 'smsclient' else k}")()
        host_env = [k for k in host_env if k != "voice" or not self.voice_disabled_reason]
        host_env = self.host_env_to_start(host_env)
        if host_env:
            rc |= self.legacy("-s", host_env)
        return 1 if rc else 0

    def host_env_to_start(self, keys) -> list[str]:
        """Probe each host env service's port: a healthy answer is left
        alone (already up — possibly another user's session of the same
        env name), a busy-but-unhealthy port fails clearly."""
        todo = []
        for k in keys:
            port = self.port(k)
            path = BY_KEY[k].health
            if port and self.probe.http_ok(port, path):
                say(f"{k:<9} up     127.0.0.1:{port} ({self.probe.ownership(port)})")
                continue
            if port and self.probe.port_in_use(port):
                raise StackError(
                    f"{k}: 127.0.0.1:{port} is occupied but {path} does not answer "
                    f"(owner: {self.probe.ownership(port)}) — stop that process "
                    f"(lsof -nP -iTCP:{port} -sTCP:LISTEN) or remap with -p {BY_KEY[k].alias}=PORT")
            todo.append(k)
        return todo

    def up(self, keys=None) -> int:
        keys = keys or self.default_keys()
        # STT participation follows voice; probe once up front.
        if "voice" in keys and "stt" not in keys:
            keys = services.ordered([*keys, "stt"])
        rc = self.start(keys)
        if rc == 0:
            envs.record_up(self.spec, echo=self.opts.echo,
                           ts_port=self.opts.ts_port)
            say(f"bdocker: env {self.spec.name} up — client "
                f"http://localhost:{self.port('client')}")
            if self.opts.browser:
                self.open_browser()
        return rc

    def _refuse_foreign_shared(self, key: str) -> str:
        """'' when this user may stop/restart the shared service, else the
        refusal message."""
        svc = BY_KEY[key]
        if svc.runtime == "docker":
            name = svc.container
            if not self.container_state(name):
                # No local container — under the external-service model
                # the gitserver may answer from a foreign daemon; that
                # instance is not this checkout's to stop.
                if key == "gitserver":
                    port = self.port("gitserver")
                    if port and self.probe.ssh_banner(port):
                        return (f"{key}: answers on keeper port {port} but has "
                                "no local container — it lives in a foreign "
                                "daemon; not touched")
                return ""
            owner = self.container_owner(name)
            if owner == "foreign":
                return (f"{key}: container {name} belongs to another user's "
                        "compose project — not touched")
            return ""
        port = self.keeper.port() if key == "pkeeper" else self.port(key)
        if not port or not self.probe.port_in_use(port):
            return ""
        if self.probe.ownership(port) != "mine":
            return (f"{key}: 127.0.0.1:{port} is owned by another user (or "
                    "uninspectable) — not touched; ask its owner")
        return ""

    def _shared_via_env_only(self, key: str, groups, explicit) -> bool:
        """Shared key reached only through the `env` alias — env
        teardown is shared-safe (env_services's shared members ride
        *up* with the env, never down). Explicit names and the
        shared/all groups still stop them."""
        return (BY_KEY[key].scope == "shared" and "env" in groups
                and "all" not in groups and "shared" not in groups
                and key not in explicit)

    def _teardown_ts_port(self) -> None:
        """Unpublish on the port this env was actually published on —
        the last-up record wins over the resolved default so stale
        mounts (an old --ts-port, or --no-tailscale on the stop call)
        are still removed."""
        rec = envs.last_up(self.spec.name) or {}
        if rec.get("ts_port"):
            self.opts.ts_port = str(rec["ts_port"])

    def stop(self, keys, groups=(), explicit=()) -> int:
        explicit = set(explicit) | self._explicit
        keys = services.stop_order(keys)
        self._teardown_ts_port()
        shared, clients, docker_env, host_env = self._partition(keys)
        rc = 0
        if host_env:
            if "env" in groups or "all" in groups:
                rc |= self.legacy("-k", "env")
            else:
                rc |= self.legacy("-k", host_env)
        if clients:
            self.require_docker()
            for k in clients:
                rc |= self.bsec(k, "down", "--env", self.spec.name)
        if docker_env:
            self.require_docker()
            rc |= self.stop_docker_env(docker_env)
            if set(self.docker_env_keys()) <= set(docker_env) and not self.runner.dry_run:
                envs.forget_up(self.spec.name)   # env stopped: echo/drift baseline reset
        for k in shared:   # already reverse-dependency order
            if self._shared_via_env_only(k, groups, explicit):
                continue
            refusal = self._refuse_foreign_shared(k)
            if refusal:
                warn(refusal)
                continue
            if k == "gitserver":
                rc |= self.bsec("gitserver", "down")
            elif k == "android":
                rc |= self.bsec("android", "down")
            else:
                rc |= self.legacy("-k", [k])
        return 1 if rc else 0

    def restart(self, keys) -> int:
        keys = services.ordered(keys)
        shared, clients, docker_env, host_env = self._partition(keys)
        rc = 0
        for k in shared:
            if self._shared_via_env_only(k, self._groups, self._explicit):
                continue
            refusal = self._refuse_foreign_shared(k)
            if refusal:
                warn(refusal)
                continue
            if k == "android":
                self.bsec("android", "down")
                rc |= self.bsec("android", "up")
            elif BY_KEY[k].runtime == "docker":
                name = BY_KEY[k].container
                if self.container_state(name):
                    rc |= self.runner.run(["docker", "restart", name]).returncode
                else:
                    rc |= getattr(self, self.SHARED_START[k])()
            else:
                rc |= self.legacy("-r", [k])
        for k in clients:
            name = services.container_name(k, self.spec.name)
            if self.container_state(name):
                rc |= self.runner.run(["docker", "restart", name]).returncode
            else:
                rc |= getattr(self, f"ensure_{'sms' if k == 'smsclient' else k}")()
        if docker_env:
            self.require_docker()
            rc |= self.restart_docker_env(docker_env)
        if host_env:
            rc |= self.legacy("-r", host_env)
        if rc == 0 and docker_env:
            envs.record_up(self.spec, echo=self.opts.echo,
                           ts_port=self.opts.ts_port)
        return 1 if rc else 0

    def build(self, keys) -> int:
        keys = services.ordered(keys)
        shared, clients, docker_env, host_env = self._partition(keys)
        rc = 0
        if "gitserver" in shared:
            rc |= self.runner.run(["docker", "build", "-t", "blue-gitserver",
                                   str(self.repo / "docker" / "gitserver")],
                                  capture=False).returncode
            if rc == 0 and self._refuse_foreign_shared("gitserver") == "":
                rc |= self.bsec("gitserver", "up")
        for k in clients:
            rc |= self.bsec(k, "up", "--env", self.spec.name, "--build")
        for k in shared:
            if k in ("pkeeper", "stt", "android"):
                say(f"{k}: nothing to build (host service)")
        if docker_env:
            self.require_docker()
            build_args = ["docker", "build"]
            if "director" in docker_env:
                build_args.append("--secretary")
            rc |= self.bsec(*build_args)
            if rc == 0:
                rc |= self.docker_up(docker_env, build=True)
                if rc == 0:
                    envs.record_up(self.spec, echo=self.opts.echo,
                                   ts_port=self.opts.ts_port)
        buildable = [k for k in host_env if k in ("client", "hud")]
        for k in host_env:
            if k not in buildable:
                say(f"{k}: nothing to build (host service)")
        if buildable:
            rc |= self.legacy("-b", buildable)
        return 1 if rc else 0

    # -- status / logs / browser ----------------------------------------------------

    def status_rows(self, keys) -> list[dict]:
        rows = []
        docker_ok = None
        for k in services.ordered(keys):
            s = BY_KEY[k]
            row = {"key": k, "alias": s.alias, "runtime": s.runtime,
                   "scope": s.scope, "port": "", "state": "", "owner": "",
                   "healthy": False, "wanted": self.participates(k)}
            if s.key == "tail":
                row.update(self.tailnet_row())
                rows.append(row)
                continue
            if s.key == "android":
                row.update(self.android_row())
                rows.append(row)
                continue
            if s.key == "gitserver":
                # External shared service — probe the keeper port, never
                # docker inspect (it may live in another daemon).
                port = self.port("gitserver")
                row["owner"] = "unknown"
                if not port:
                    row["state"] = "absent (no keeper port)"
                else:
                    row["port"] = str(port)
                    if self.probe.ssh_banner(port):
                        row["state"] = "ok"
                        row["healthy"] = True
                    elif self.probe.port_in_use(port):
                        row["state"] = "port busy, no ssh"
                    else:
                        row["state"] = "absent"
                rows.append(row)
                continue
            if s.runtime == "docker":
                if docker_ok is None:
                    docker_ok = self.runner.run(["docker", "info", "--format",
                                                 "{{.ServerVersion}}"],
                                                mutating=False).returncode == 0
                names = self.containers(k)
                if not docker_ok:
                    row["state"] = "docker unreachable"
                elif not names:
                    row["state"] = "not configured"
                else:
                    states = [self.container_state(n) or "absent" for n in names]
                    row["state"] = ",".join(states) if len(names) > 1 else states[0]
                    row["healthy"] = all(st == "running" for st in states)
                    if s.scope == "shared":
                        row["owner"] = self.container_owner(names[0])
                ports = []
                if s.health:
                    ports = [p for n in names
                             if (p := self.expected_container_port(k, n))]
                if ports:
                    row["port"] = ",".join(str(p) for p in ports)
                    if row["healthy"]:
                        row["healthy"] = all(self.probe.http_ok(p, s.health) for p in ports)
                        if not row["healthy"]:
                            row["state"] += " (no http)"
                elif s.health and row["healthy"]:
                    row["healthy"] = False
                    row["state"] += " (no port)"
                if s.key == "smsclient":
                    # Raw TCP listener — no HTTP probe; show the env's
                    # app port (the phone points at it).
                    p = self.port(k)
                    if p:
                        row["port"] = str(p)
            else:
                port = self.keeper.port() if k == "pkeeper" else self.port(k)
                row["port"] = str(port) if port else "-"
                if port:
                    row["healthy"] = self.probe.http_ok(port, s.health)
                    if row["healthy"]:
                        row["state"] = "up"
                        row["owner"] = self.probe.ownership(port)
                    elif self.probe.port_in_use(port):
                        row["state"] = "port busy, unhealthy"
                    else:
                        row["state"] = "down"
                else:
                    row["state"] = "no port"
            rows.append(row)
        return rows

    def android_row(self) -> dict:
        """adb-reverse supervisor liveness — its pidfile lives under the
        invoking user's config dir; `bsec android status` has the device
        and binding detail."""
        pidfile = paths.config_dir() / "android-reverse.pid"
        try:
            pid = int(pidfile.read_text().strip())
            os.kill(pid, 0)
            return {"port": "-", "state": f"up (pid {pid})",
                    "healthy": True, "owner": "mine"}
        except (OSError, ValueError):
            return {"port": "-", "state": "down"}

    def tailnet_row(self) -> dict:
        """Publish state for the tailnet row — `tailscale serve status`
        is the only source (the mounts live in tailscaled)."""
        if not self.opts.ts_port:
            return {"port": "-", "state": "not enabled"}
        row = {"port": str(self.opts.ts_port)}
        ts = tailscale.cli()
        if not ts:
            return row | {"state": "tailscale CLI not found"}
        status = self.runner.out([ts, "serve", "status"])
        if status is None:
            return row | {"state": "tailscaled unreachable"}
        m = tailscale.mounts(status, self.opts.ts_port)
        if not m:
            return row | {"state": "not published"}
        dead = [p for p, t in m.items()
                if not self.probe.port_in_use(tailscale.target_port(t))]
        state = f"published ({' '.join(sorted(m))})"
        if dead:
            state += f" · backend down: {' '.join(sorted(dead))}"
        return row | {"state": state, "healthy": not dead}

    def status(self, keys=None) -> int:
        keys = keys or [s.key for s in services.SERVICES]
        if not self.keeper.reachable():
            host, port = self.keeper.address()
            warn(f"Port Keeper unreachable on {host}:{port} — ports unknown")
        try:
            ports_ok = True
            self.ports()
        except StackError as e:
            ports_ok = False
            warn(str(e))
        say(f"env {self.spec.name} ({self.spec.kind}) · compose project "
            f"{self.spec.compose_project} · home {self.spec.home}")
        host, port = self.keeper.address()
        say(f"keeper {host}:{port} · docker context {self.docker_context()}")
        if self.spec.expires_at:
            say(f"expires {time.strftime('%Y-%m-%d %H:%M', time.localtime(self.spec.expires_at))}")
        if not ports_ok:
            return 1
        rows = self.status_rows(keys)
        say(f"{'SERVICE':<11}{'ALIAS':<10}{'RUNTIME':<8}{'SCOPE':<7}{'PORT':<7}{'OWNER':<9}STATE")
        rc = 0
        for r in rows:
            mark = "ok " if r["healthy"] else ("-- " if not r["wanted"] else "!! ")
            say(f"{r['key']:<11}{r['alias']:<10}{r['runtime']:<8}{r['scope']:<7}"
                f"{r['port']:<7}{r['owner'] or '-':<9}{mark}{r['state']}"
                f"{'' if r['wanted'] else ' (not enabled)'}")
            if r["wanted"] and not r["healthy"]:
                rc = 1
        if self.drifted(launch=False):
            say(f"drift: config changed since the last up — bdocker -e {self.spec.name} -r env")
        return rc

    def logs(self, keys) -> int:
        rc = 0
        for k in services.ordered(keys):
            s = BY_KEY[k]
            if s.runtime == "docker":
                names = self.containers(k)
                if not names:
                    say(f"{k}: not configured for env {self.spec.name}")
                for n in names:
                    say(f"== {n} ==")
                    argv = ["docker", "logs", "--tail", str(self.opts.tail)]
                    if self.opts.follow:
                        argv.append("-f")
                    rc |= self.runner.run([*argv, n], capture=False,
                                          mutating=False).returncode
            else:
                if k == "tail":
                    say("tail: no window — mounts live in tailscaled "
                        "(inspect: tailscale serve status)")
                    continue
                if k == "android":
                    say(f"android: no window — supervisor log "
                        f"{paths.config_dir()}/android-reverse.log "
                        "(inspect: bsec android status)")
                    continue
                say(f"{k}: host window in screen session 'bluebutton-{self.spec.name}' "
                    f"— attach: bdocker -e {self.spec.name} -x")
        return 1 if rc else 0

    def attach(self) -> int:
        return self.legacy("-x", [])

    def open_browser(self) -> None:
        port = self.port("client")
        if not port:
            warn("no web client port — browser not opened")
            return
        self.wait_http(port, "/", "web client")
        url = f"http://localhost:{port}"
        if self.runner.dry_run:
            say(f"+ open {url}")
            return
        opener = shutil.which("open") or shutil.which("xdg-open")
        if opener:
            self.runner.run([opener, url])
        else:
            webbrowser.open(url)
