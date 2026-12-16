"""Host-mode envs — host-single / host-multi: the WHOLE env delegates
to the host window engine (``scripts/blauncher``) with the REAL
``agent_config.yaml`` — never the docker-multi host-view stub.

bdocker stays the single surface: it resolves the env, the secretary
home, the keeper ports and the launch metadata (the keeper ``groups:``
launch profile — the same source ``bdirector`` eval'd for folder /
sidecar / home overrides), then hands the operation to blauncher
verbatim. The launcher's own ``-s/-b/-r/-k/-S`` LIST vocabulary accepts
the canonical service spellings, so ops pass through untranslated.

Routing lives in ``modes.py`` — bdocker never relies on the launcher's
``docker_detect`` auto-detection (it stays as the fallback for direct
``blauncher`` invocation only).
"""
from __future__ import annotations

import os
from pathlib import Path

from . import doctor, envs, paths, probe, services, tailscale
from .envs import EnvSpec
from .keeper import Keeper, KeeperError
from .lifecycle import Options, StackError, say, warn
from .runner import Runner
from .services import BY_KEY

# Env-scoped keeper roles a host env owns — the same set bdirector
# registered for run_blue_director.sh. The sidecar's ``blue-agent``
# record and the shared ``stt-server`` join separately (the sidecar
# rides the *dev* record when launches share a checkout's blue-agent).
ENV_ROLES = ("voice-server", "blue-director", "blue-agent-secretary",
             "blue-web-client", "blue-hud", "blue-sms-client")

# Shared sidecar = the dev env's 'blue-agent' record (bdirector's rule:
# whichever env launched it first).
SHARED_SIDECAR_ENV = "dev"

# Envs a given env compares sidecar dirs against — bdirector's
# OTHER_ENV_NAMES (custom envs compare against all three).
OTHER_ENVS = {"dev": ("beta", "dev_e2e"),
              "beta": ("dev", "dev_e2e"),
              "dev_e2e": ("dev", "beta")}
OTHER_DEFAULT = ("dev", "beta", "dev_e2e")


class HostStack:
    """A docker-less env — every service rides the host launcher."""

    def __init__(self, spec: EnvSpec, mode: str, *, lane: str | None = None,
                 opts: Options | None = None, runner: Runner | None = None,
                 keeper: Keeper | None = None, cfg: dict | None = None,
                 repo: Path = paths.REPO, probes=probe):
        self.spec = spec
        self.mode = mode
        # --single-user/--multi-user compat flags override the resolved
        # lane for this invocation (bdirector passed them through).
        self.lane = lane or mode
        self.opts = opts or Options()
        self.runner = runner or Runner()
        self.keeper = keeper or Keeper()
        self.cfg = cfg if cfg is not None else {}
        self.repo = repo
        self.probe = probes
        self.read_only = False
        self._ports: dict | None = None
        self._profiles: dict = {}
        self._sidecar_mode: str | None = None

    # -- launch metadata -------------------------------------------------

    def launch_profile(self, env: str) -> dict:
        """The keeper ``groups:`` launch profile for an env — folder /
        sidecar_dir / pkeeper_dir / home_dir; {} when absent."""
        if env not in self._profiles:
            self._profiles[env] = self.keeper.launch(env)
        return self._profiles[env]

    def env_folder(self, env: str) -> Path:
        """The positional default checkout for an env — dev/dev_e2e
        share the non-beta checkout, beta lives at the ``-beta``
        sibling, custom envs ride the running checkout (bdirector's
        FOLDER defaults)."""
        name = self.repo.name
        if env == "beta":
            if name.endswith("-beta"):
                return self.repo
            return self.repo.parent / f"{name}-beta"
        if name.endswith("-beta"):
            return self.repo.parent / name.removesuffix("-beta")
        return self.repo

    def folder(self) -> Path:
        """The selected env's code checkout — BLUE_SECRETARY_<ENV>_DIR
        or the launch profile's ``folder`` when readable (a profile
        pointing at another user's checkout falls back, like
        bdirector)."""
        env = self.spec.name
        explicit = os.environ.get(f"BLUE_SECRETARY_{env.upper()}_DIR")
        if explicit:
            return Path(explicit).expanduser()
        prof = self.launch_profile(env).get("folder")
        if prof:
            p = Path(prof).expanduser()
            if ((p / "scripts" / "blauncher" / "blauncher").is_file()
                    or (p / "scripts" / "run_blue_director.sh").is_file()):
                return p
            warn(f"launch profile folder {p} is not readable — "
                 "using the local checkout")
        return self.env_folder(env)

    def launcher(self) -> Path:
        return paths.host_launcher(self.folder())

    def sidecar_dir(self, env: str) -> Path:
        """The env's blue-agent checkout — launch profile first, then
        ``<checkout>/blue-agent`` (bdirector's default)."""
        prof = self.launch_profile(env).get("sidecar_dir")
        if prof:
            return Path(prof).expanduser()
        folder = self.folder() if env == self.spec.name else self.env_folder(env)
        return folder / "blue-agent"

    def pkeeper_dir(self) -> Path:
        prof = self.launch_profile(self.spec.name).get("pkeeper_dir")
        if prof:
            return Path(prof).expanduser()
        return self.folder() / "port-keeper"

    def sidecar_mode(self) -> str:
        """shared when another env's launch points at the same
        blue-agent dir (both envs serve one sidecar; the dev record
        wins); --sidecar overrides."""
        if self.opts.sidecar:
            return self.opts.sidecar
        if self._sidecar_mode is None:
            own = os.path.normpath(str(self.sidecar_dir(self.spec.name)))
            others = OTHER_ENVS.get(self.spec.name, OTHER_DEFAULT)
            self._sidecar_mode = "private"
            for other in others:
                if other == self.spec.name:
                    continue
                if own == os.path.normpath(str(self.sidecar_dir(other))):
                    self._sidecar_mode = "shared"
                    break
        return self._sidecar_mode

    def home(self) -> Path:
        """--home > BLUE_SECRETARY_<ENV>_HOME > the profile's home_dir >
        the config-resolved home (agent.secretary.user.path or the
        default data dir)."""
        if self.spec.home_explicit:
            return self.spec.home
        env_var = os.environ.get(f"BLUE_SECRETARY_{self.spec.name.upper()}_HOME")
        if env_var:
            return Path(env_var).expanduser()
        prof = self.launch_profile(self.spec.name).get("home_dir")
        if prof:
            return Path(prof).expanduser()
        return self.spec.home

    # -- ports -------------------------------------------------------------

    def _role(self, env: str, role: str) -> int | None:
        if self.read_only:
            return self.keeper.resolve(env, role)
        try:
            return self.keeper.register(env, role)
        except KeeperError as e:
            raise StackError(
                f"{e}\n  remediation: start Port Keeper (bdocker -s pk as "
                "its owner) or check PKEEPER_SERVER_URL") from e

    def ports(self) -> dict:
        """keeper role -> port. Mutating ops register (idempotent);
        read-only callers (status/doctor/logs/down) resolve only —
        inspecting an env never creates keeper state."""
        if self._ports is not None:
            return self._ports
        p: dict = {}
        if self.spec.kind == "ephemeral":
            p.update(self.spec.ports)
        elif self.read_only and not self.keeper.reachable():
            pass
        else:
            for role in ENV_ROLES:
                port = self._role(self.spec.name, role)
                if port:
                    p[role] = port
            sidecar_env = (SHARED_SIDECAR_ENV
                           if self.sidecar_mode() == "shared"
                           else self.spec.name)
            port = self._role(sidecar_env, "blue-agent")
            if port:
                p["blue-agent"] = port
            stt = self.keeper.resolve("shared", "stt-server")
            if stt is None and not self.read_only \
                    and not self.opts.stt_reuse_only:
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

    def port(self, role: str) -> int:
        return int(self.ports().get(role) or 0)

    # -- the delegation -----------------------------------------------------

    def flags_argv(self) -> list[str]:
        """The bdirector-equivalent flag tail: home, the -p port map,
        sidecar + pkeeper dirs, the mode lane and the forwarded
        compat flags."""
        p = self.ports()
        pairs = [f"{envs.LEGACY_PORT_KEYS[r]}={port}" for r, port in p.items()
                 if r in envs.LEGACY_PORT_KEYS and port]
        argv = ["-e", self.spec.name, "--home", str(self.home()),
                "-p", ",".join(pairs),
                "--sidecar-dir", str(self.sidecar_dir(self.spec.name)),
                "--pkeeper-dir", str(self.pkeeper_dir()),
                "--sidecar", self.sidecar_mode(),
                "--single-user" if self.lane == "host-single"
                else "--multi-user"]
        if self.opts.stt_reuse_only:
            argv.append("--stt-reuse-only")
        if not self.opts.seed_grants:
            argv.append("--no-seed-grants")
        if self.opts.reload:
            argv.append("--reload")
        if self.opts.echo:
            argv.append("--echo")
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
        if self.opts.browser:
            argv.append("-br")
        return argv

    def child_env(self) -> dict:
        envs.install_shim(self.repo, root=self.spec.shim_dir())
        extra = self.spec.subprocess_env()
        # The REAL env config — never the docker-multi host-view stub.
        extra["BSEC_AGENT_CONFIG"] = str(self.spec.agent_config)
        # The launcher's own keeper client honors PORT_KEEPER_PORT.
        extra["PORT_KEEPER_PORT"] = str(self.keeper.port())
        extra.update(tailscale.allow_env())
        return extra

    def invoke(self, op_args) -> int:
        """One blauncher call: flags + op args, output streamed."""
        launcher = self.launcher()
        if not launcher.is_file():
            raise StackError(
                f"no lifecycle launcher under {self.folder()}/scripts — "
                f"is the '{self.spec.name}' checkout present?")
        try:
            self.home().mkdir(parents=True, exist_ok=True)
        except OSError:
            pass  # the launcher's own --home check reports it
        argv = [str(launcher), *self.flags_argv(),
                *[str(a) for a in op_args]]
        return self.runner.run(argv, env=self.child_env(),
                               capture=False).returncode

    def teardown_ts_port(self) -> None:
        """Unpublish on the port this env was actually published on —
        the last-up record wins over the resolved default."""
        rec = envs.last_up(self.spec.name) or {}
        if rec.get("ts_port"):
            self.opts.ts_port = str(rec["ts_port"])


def _join_list(values) -> str:
    return ",".join(services.split_list(values))


def run(spec: EnvSpec, cfg: dict, mode: str, o: dict, args: list,
        status_lists: list, status_bare: bool, opts: Options,
        runner: Runner, keeper: Keeper, read_only: bool,
        repo: Path = paths.REPO) -> int:
    lane = ("host-single" if o["single_user"]
            else "host-multi" if o.get("multi_user") else mode)
    host = HostStack(spec, mode, lane=lane, opts=opts, runner=runner,
                     keeper=keeper, cfg=cfg, repo=repo)
    host.read_only = read_only
    action = o["action"]

    if action == "doctor":
        checks = doctor.static_checks(spec)
        if not o["static"]:
            checks += doctor.host_live_checks(host)
        return doctor.report(checks)

    if o["attach"]:
        return host.invoke(["-x"])

    if action == "logs":
        if len(args) > 1:
            raise StackError("host windows follow one service at a time — "
                             "repeat `logs <svc>` or attach the session "
                             f"(bdocker -e {spec.name} -x)")
        if args:
            return host.invoke(["-x", args[0]])
        say(f"host windows live in screen session 'bluebutton-{spec.name}' "
            f"— attach: bdocker -e {spec.name} -x  ·  one window's log: "
            f"bdocker -e {spec.name} logs <svc>")
        return 0

    # Env teardown (--kill naming env/all, or `down`) unpublishes on the
    # recorded ts_port — the mounts must go even when defaults changed.
    kill_groups = services.expand(o["kill"])[1] if o["kill"] else set()
    tearing_down = action == "down" or bool(kill_groups & {"env", "all"})
    if tearing_down or o["kill"]:
        host.teardown_ts_port()

    mutating = (action in (None, "up") and not o["kill"]
                and not status_lists and not status_bare) \
        or o["start"] or o["restart"] or o["build"]
    if mutating and not runner.dry_run:
        bad = doctor.blocking(doctor.static_checks(spec))
        if bad:
            doctor.report(bad)
            raise StackError(
                f"env {spec.name}: configuration not ready for a {mode} launch")

    if action == "down":
        rc = host.invoke(["-k", "env"])
    elif action == "status":
        rc = host.invoke(["-S", ",".join(args)] if args else ["-S"])
    else:
        op: list = []
        if o["kill"]:
            op += ["-k", _join_list(o["kill"])]
        if o["restart"]:
            op += ["-r", _join_list(o["restart"])]
        if o["build"]:
            op += ["-b", _join_list(o["build"])]
        if o["start"]:
            op += ["-s", _join_list(o["start"])]
        if action in (None, "up") and args:
            op += ["-s", ",".join(args)]
        if status_lists:
            op += ["-S", _join_list(status_lists)]
        elif status_bare:
            op += ["-S"]
        rc = host.invoke(op)

    if rc != 0 or runner.dry_run:
        return rc
    if tearing_down:
        envs.forget_up(spec.name)
    elif mutating:
        envs.record_up(spec, echo=opts.echo, ts_port=opts.ts_port)
        if action in (None, "up") and not o["kill"] \
                and not (o["start"] or o["restart"] or o["build"]
                         or status_lists or status_bare):
            say(f"bdocker: env {spec.name} up — client "
                f"http://localhost:{host.port('blue-web-client')}")
    return rc
