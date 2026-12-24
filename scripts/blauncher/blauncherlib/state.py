"""state.py — Launcher state: the bash globals as a dataclass, the
subprocess seam, and the ports-file/.hist/.pgid record helpers.

Shared primitives (LaunchError, die, WINMARK, ROOT/SHIM paths) live
here too so every other module can import them without a cycle.
"""
from __future__ import annotations

import os
import platform
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent.parent
SHIM = ROOT / "port-keeper" / "scripts" / "screen_stack_shim.sh"
SCREEN_STACK_LIB = ROOT / "port-keeper" / "scripts" / "screen_stack.sh"

# Window commands start by recording their own PGID (<session>-<title>
# .pgid next to the .hist) so a later op can find the window.
WINMARK = 'ps -o pgid= -p $$ 2>/dev/null | tr -d " " > '


class LaunchError(Exception):
    """A fatal, user-facing error — the launcher reports it and exits 1."""

    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


def die(message: str, code: int = 1):
    print(message, file=sys.stderr)
    raise LaunchError(message, code)


@dataclass
class LauncherState:
    """All launcher state — the bash globals, names mirrored."""

    environ: dict = field(default_factory=lambda: dict(os.environ))
    root: Path = ROOT
    home: str = ""

    env: str = ""
    session: str = "bluebutton"
    shared_session: str = "blue-agent"
    stt_session: str = "blue-stt"

    voice_port: int = 8765
    agent_port: int = 8766
    sidecar_port: int = 8767
    secagent_port: int = 8771
    client_port: int = 5177
    stt_port: int = 8773
    sms_port: int = 8791
    pkeeper_port: int = 0
    sidecar_dir: str = ""
    sidecar_mode: str = "private"
    home_dir: str = ""
    home_explicit: bool = False
    pkeeper_dir: str = ""

    # Default boot set — the services a bare launch starts. Linux runs
    # single-user (host-single mode) without voice (and therefore
    # without the shared STT).
    run_voice: int = 1
    run_agent: int = 1
    run_sidecar: int = 1
    run_secagent: int = 1
    run_client: int = 1
    run_stt: int = 1
    run_android: int = 0
    run_git: int = 0
    stt_reuse_only: int = 0
    seed_grants_flag: int = 1
    no_secagent: int = 0
    single_user: int = 0
    ts_port: str = ""
    ts_log: str = "/dev/null"
    ts_warn: str = ""

    reload: int = 0
    open_browser_flag: int = 0
    # -x: None = flag absent, "" = bare session attach, a service key
    # = attach/follow that service.
    attach: str | None = None
    kill_window: int = 0
    pk_reinstall: int = 0
    echo: int = 0
    # Which server runs the client window: "dev" (vite dev, the
    # default), "preview" (vite preview — --preview), "caddy" (the
    # release image's static dist/ + /agent,/voice proxy — no Node
    # process at runtime).
    client_web: str = "dev"

    # Ops — per action, explicit keys vs group tokens (env/shared/all);
    # groups matter because a group restart only touches services
    # already in the stack while an explicitly named one always
    # restarts (stopped = start).
    ops_kill_keys: list = field(default_factory=list)
    ops_kill_groups: list = field(default_factory=list)
    ops_restart_keys: list = field(default_factory=list)
    ops_restart_groups: list = field(default_factory=list)
    ops_start_keys: list = field(default_factory=list)
    ops_start_groups: list = field(default_factory=list)
    ops_build_keys: list = field(default_factory=list)
    ops_build_groups: list = field(default_factory=list)
    ops_kill: list = field(default_factory=list)
    ops_restart: list = field(default_factory=list)
    ops_start: list = field(default_factory=list)
    ops_build: list = field(default_factory=list)
    ops_status: list = field(default_factory=list)
    status_implicit_all: int = 0
    docker_up_build: int = 0

    # Docker runtime state — resolved by docker_detect() from the env's
    # agent_config.yaml.
    bsec: str = ""
    docker_users: str = ""
    docker_secagent: str = ""
    docker_director: str = ""
    docker_telegram: str = ""
    docker_sms: str = ""
    denv: str = "dev"

    # env_services — the agent_config.yaml root list that redefines the
    # `env` group for this env. Resolved once, lazily.
    env_services_done: int = 0
    env_services_resolved: list = field(default_factory=list)

    shared_ports_dir: str = ""
    ports_dir: str = ""
    supervisor: str = ""
    screen_stack_run_dir: str = ""
    screen_stack_log_dir: str = ""
    backend_resolved: str = ""

    restart_wait: int = 0

    ident_voice: str = ""
    ident_agent: str = ""
    ident_sidecar: str = ""
    ident_secagent: str = ""
    ident_stt: str = ""
    ident_telegram: str = ""
    ident_smsclient: str = ""
    sidecar_ident_env: str = ""

    # Shared prelude the builders interpolate — computed once per
    # invocation by window_env().
    win_pk_env: str = ""
    win_repo_env: str = ""
    win_sidecar_repo_env: str = ""
    win_stt_env: str = ""
    win_docker_sc_env: str = ""
    win_reload_flag: str = ""
    win_backend_flag: str = ""

    # The env's Telegram + SMS clients — wiring resolved lazily from
    # Port Keeper (resolve_telegram_env / resolve_sms_env).
    tg_resolved: str = ""
    tg_token: str = ""
    tg_dir_token: str = ""
    tg_stt_token: str = ""
    tg_config: str = ""
    sms_resolved: str = ""
    sms_config: str = ""
    sms_dir_token: str = ""

    def __post_init__(self):
        if not self.home:
            self.home = self.environ.get("HOME", str(Path.home()))
        if not self.pkeeper_port:
            self.pkeeper_port = int(self.environ.get("PORT_KEEPER_PORT", "3000"))
        if not self.restart_wait:
            self.restart_wait = int(self.environ.get("RESTART_WAIT", "30"))
        if not self.sidecar_dir:
            self.sidecar_dir = str(self.root / "blue-agent")
        if not self.pkeeper_dir:
            self.pkeeper_dir = str(self.root / "port-keeper")
        if not self.bsec:
            self.bsec = str(self.root / "scripts" / "bsec")
        if platform.system() == "Linux":
            self.single_user = 1
            self.run_voice = 0
            self.run_stt = 0
        if not self.shared_ports_dir:
            self.shared_ports_dir = f"{self.home}/.cache/blue-director/screen-sessions"
        if not self.screen_stack_run_dir:
            self.screen_stack_run_dir = self.shared_ports_dir
        if not self.screen_stack_log_dir:
            self.screen_stack_log_dir = f"{self.home}/.cache/blue-director/logs"

    # ------------------------------------------------------------------
    # Subprocess plumbing
    # ------------------------------------------------------------------
    def run(self, argv, capture=False, env_extra=None, cwd=None):
        """Run an external command; capture=True pipes output."""
        env = dict(self.environ)
        argv = [str(a) for a in argv]
        if env_extra:
            env.update(env_extra)
        if capture:
            return subprocess.run(argv, capture_output=True, text=True,
                                  env=env, cwd=cwd)
        return subprocess.run(argv, env=env, cwd=cwd)

    @staticmethod
    def _must(rc):
        """errexit mirror — a bare call at top level aborts the script on
        a nonzero rc (inside `|| rc=1` aggregation it would be swallowed,
        which is why the ops runners capture rcs instead)."""
        if rc:
            raise LaunchError("subcommand failed", rc)

    def out(self, argv, env_extra=None):
        """Captured stdout of a probe command ('' on failure)."""
        proc = self.run(argv, capture=True, env_extra=env_extra)
        return proc.stdout.strip() if proc.returncode == 0 else ""

    @staticmethod
    def is_port(value) -> bool:
        s = str(value)
        return s.isdigit() and 1 <= int(s) <= 65535

    # ------------------------------------------------------------------
    # Home/secrets prep — launch-time home provisioning
    # ------------------------------------------------------------------
    def sync_home_tools(self):
        """Copy home-skel/scripts into the home when they differ — the
        install syncs them once, but the launch is where staleness
        actually hurts. cmp-gated so an unchanged file is never
        rewritten."""
        src = Path(self.root / "home-skel" / "scripts")
        dst = Path(self.home_dir) / "scripts"
        if not src.is_dir():
            return
        dst.mkdir(parents=True, exist_ok=True)
        for f in sorted(src.iterdir()):
            if not f.is_file():
                continue
            target = dst / f.name
            if not target.exists() or f.read_bytes() != target.read_bytes():
                import shutil
                shutil.copyfile(f, target)
                print(f"home: synced scripts/{f.name}")

    def load_local_env(self):
        """Per-developer secrets — owner-private XDG path wins; the
        in-home .local.env is a deprecated fallback."""
        xdg = f"{self.home}/.config/blue-director/local.env"
        if os.path.isfile(xdg):
            self._source_env_file(xdg)
        elif os.path.isfile(f"{self.home_dir}/.local.env"):
            print(f"note: {self.home_dir}/.local.env is deprecated — move it "
                  f"to {xdg}", file=sys.stderr)
            self._source_env_file(f"{self.home_dir}/.local.env")

    def _source_env_file(self, path):
        """`set -a; . file` equivalent — apply the file's vars to the
        launcher environment so service windows inherit them."""
        proc = self.run(
            ["bash", "-c", 'set -a; . "$1"; set +a; env', "_", path],
            capture=True)
        if proc.returncode != 0:
            return
        skip = {"PWD", "SHLVL", "_"}
        for line in proc.stdout.splitlines():
            k, _, v = line.partition("=")
            if not k or k in skip:
                continue
            if self.environ.get(k) != v:
                self.environ[k] = v

    # ------------------------------------------------------------------
    # Filesystem record helpers
    # ------------------------------------------------------------------
    def env_ports_file(self):
        return f"{self.ports_dir}/{self.session}"

    def shared_ports_file(self):
        return f"{self.shared_ports_dir}/{self.shared_session}"

    def stt_ports_file(self):
        return f"{self.shared_ports_dir}/{self.stt_session}"

    # Window title for an env service (env label suffix).
    def svc_title(self, key):
        return f"{key}:{self.env}" if self.env else key

    @staticmethod
    def _stem(title):
        return title.translate({ord(":"): "_", ord(" "): "_"})

    # .hist / .pgid records for one window. Env windows live under
    # PORTS_DIR, shared-session windows under SHARED_PORTS_DIR.
    def win_hist(self, session, ports_dir, title):
        return f"{ports_dir}/{session}-{self._stem(title)}.hist"

    def win_marker(self, session, ports_dir, title):
        return f"{ports_dir}/{session}-{self._stem(title)}.pgid"

    # The recorded launch set — 'svc port' pairs, one per line. Bare
    # number lines (pre-lifecycle format) come back with an empty svc.
    @staticmethod
    def ports_file_read(path):
        try:
            return Path(path).read_text()
        except OSError:
            return ""

    # Port recorded for SVC in env_ports_file ("" when absent or in the
    # legacy svc-less format).
    def ports_file_get(self, svc):
        for line in self.ports_file_read(self.env_ports_file()).splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == svc:
                return parts[1]
        return ""

    # All recorded ports (any format).
    def ports_file_ports(self):
        out = []
        for line in self.ports_file_read(self.env_ports_file()).splitlines():
            parts = line.split()
            if parts:
                out.append(parts[-1])
        return out

    # Services recorded in env_ports_file — legacy bare ports map back
    # through the current port vars.
    def ports_file_svcs(self):
        svcs = []
        for line in self.ports_file_read(self.env_ports_file()).splitlines():
            parts = line.split()
            if not parts:
                continue
            if len(parts) >= 2:
                svcs.append(parts[0])
                continue
            port = parts[0]
            for svc in self.env_svcs():
                if self.svc_port(svc) == port:
                    svcs.append(svc)
                    break
        return svcs

    @staticmethod
    def env_svcs():
        # Env-scope services able to own a ports-file line — the legacy
        # bare-port map walks this list (portless rows can't appear).
        from .services import ENV_SVCS
        return ENV_SVCS

    # svc port — upsert into env_ports_file
    def ports_file_set(self, svc, port):
        f = Path(self.env_ports_file())
        Path(self.ports_dir).mkdir(parents=True, exist_ok=True)
        lines = [l for l in self.ports_file_read(f).splitlines()
                 if l.split() and l.split()[0] != svc]
        lines.append(f"{svc} {port}")
        self._atomic_write(f, "\n".join(lines) + "\n")

    # svc — drop from env_ports_file
    def ports_file_del(self, svc):
        f = Path(self.env_ports_file())
        if not f.exists():
            return
        lines = [l for l in self.ports_file_read(f).splitlines()
                 if l.split() and l.split()[0] != svc]
        self._atomic_write(f, "\n".join(lines) + ("\n" if lines else ""))

    @staticmethod
    def _atomic_write(path, content):
        # Temp file beside the target: os.replace can't cross
        # filesystems (hosts where /tmp is tmpfs or another mount).
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="blueports.", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(content)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # Version stamp — captured once at boot so the windows report the
    # checkout their code actually came from even if it moves
    # afterwards. Prints the BLUE_REPO_* assignments for one repo dir;
    # empty output (no git, not a repo) is fine — GET /version falls
    # back to asking git itself.
    def repo_version_env(self, repo_dir):
        sha = self.out(["git", "-C", str(repo_dir), "rev-parse", "HEAD"])
        if not sha:
            return ""
        branch = self.out(["git", "-C", str(repo_dir), "symbolic-ref",
                           "--short", "HEAD"])
        date = self.out(["git", "-C", str(repo_dir), "show", "-s",
                         "--format=%cI", "HEAD"])
        dirty = "1" if self.out(["git", "-C", str(repo_dir), "status",
                                 "--porcelain"]) else "0"
        return (f"BLUE_REPO_SHA='{sha}' BLUE_REPO_BRANCH='{branch or 'unknown'}' "
                f"BLUE_REPO_DATE='{date or 'unknown'}' BLUE_REPO_DIRTY='{dirty}'")
