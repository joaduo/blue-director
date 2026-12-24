"""cli.py — argument parsing + validation, the Typer app and the
process entry point.

Bash parity notes:
- `-S` greedily consumes the next argv as a service list only when it
  doesn't start with '-' — a bare `-S` is the whole-stack report.
- `-h`, `-v`, `-ls` exit immediately when reached — sequential
  semantics, not "flag present anywhere". typer would treat them as
  eager flags, so `cli.py` walks argv itself for the early exits,
  then hands the rest to typer.
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from typing import List, Optional

import typer
try:
    # Typer ≥0.16 vendors click — its parser raises exceptions from the
    # vendored tree, not `click.exceptions`.
    from typer._click.exceptions import ClickException, UsageError
except ImportError:                                        # pragma: no cover
    from click.exceptions import ClickException, UsageError
from typing_extensions import Annotated

from .services import GROUPS, SVC_TABLE
from .state import die

USAGE_TEXT = """
  -e,  --env NAME           Env label — session 'bluebutton-NAME' + window
                            titles (dev|beta|e2e alias to the named envs;
                            e2e = dev_e2e)
  -p,  --ports SVC=PORT[,SVC=PORT...]
                            Per-service port assignment — keys or aliases:
                            vo voice (8765) · dr director (8766) · wk
                            sidecar (8767) · sec secagent (8771) · web
                            client (5177) · stt (8773) ·
                            sms SMS client (8791)
      --sidecar-dir DIR     blue-agent repo (default <repo>/blue-agent)
      --pkeeper-dir DIR     port-keeper repo (default <repo>/port-keeper)
      --sidecar MODE        shared|private (default private)
      --single-user         Run as the current user — host-single mode
                            (Linux default; no account isolation)
      --multi-user          Isolated OS accounts — host-multi mode; undoes
                            the Linux host-single default (needs `bsec user
                            add` users + agent.secretary.user in the config)
      --stt-reuse-only      Use the shared STT only if it already answers;
                            never start it (ephemeral envs — RAM). Down →
                            warn, takes fail until it answers (groq fallback aside)
      --no-seed-grants      Skip the registry grant seeding (keeper-
                            provisioned envs, e.g. bdev ephemeral ones)
      --ts-port PORT        Publish the stack on the tailnet through
                            Tailscale Serve at https://<machine>:PORT
                            (/ client, /agent, /voice); removed by -k env
      --home DIR            Secretary home dir (default: $ROOT/secretary-home)
      --reload              Pass --reload to the uvicorn servers
      --echo                Secretary echo backend (testing, no agent sidecar)
      --preview             Client serves the built bundle (vite preview)
                            instead of the dev server — applies to any
                            web start/restart of this invocation
      --web-server MODE     Which server runs the client window:
                            dev|preview|caddy (default dev; --preview
                            is shorthand for 'preview'; caddy serves
                            the baked dist/ and proxies /agent,/voice —
                            the release image's server)
      --pkeeper-reinstall   Reinstall the port-keeper package + shim
                            from --pkeeper-dir before launching (beta
                            stacks — the shim tracks the launching env)

  Service ops (LIST = keys/aliases/roles or env|shared|all; see the
  service table: vo dr wk sec web dk stt pk git and sms tg tail — the
  bdocker-canonical names director|workers also resolve):

  -s,  --start LIST         Start stopped services; no-op when running —
                            'env' tops up every missing service of this
                            env session, a fresh session gets a
                            partial stack
  -b,  --build LIST         Per-service build step: web = npm install +
                            bundle build + relaunch in preview mode (the
                            built bundle instead of `npm run dev`),
                            docker = image rebuild; other
                            services report nothing to build
  -r,  --restart LIST       Restart running services in place — TERM →
                            grace → KILL the window process group,
                            relaunch a freshly built command (same as
                            -s: current ports/env/flags); a stopped
                            service is started instead
  -k,  --kill LIST          Stop services. 'env' tears the whole session
                            down (all windows + docker containers +
                            tailscale mounts); a single env service
                            keeps its window shell — --kill-window
                            removes it; shared services stop their own
                            session/daemon
      --kill-window         With -k: also kill the window shell
                            (default keeps it — a later -s relaunches
                            in place and the .hist survives either way)
  -S,  --status [LIST]      Per-service status; bare -S reports the whole
                            stack (exit 1 when an expected service is down)
  -ls, --list-services      Print the service table — every key, alias,
                            keeper role and scope the LISTs accept —
                            and exit (bdirector -ls shows it too)
  -br, --browser            Open the client in a browser
  -x,  --attach [SVC]       Attach to the '$SESSION' screen session —
                            with SVC, to that service's window
                            (screen -x -p). A service with no screen
                            window gets its log followed instead
                            (docker logs -f / tail -f; Ctrl-C exits).
                            Daemon backend: tails the session logs
                            (~/.cache/blue-director/logs/$SESSION-*.log)
      --supervisor MODE     auto|screen|daemon (default auto — screen if it
                            can create sessions, else detached processes
                            with pidfiles + ~/.cache/blue-director/logs)
  -v,  --version            Print the checkout version stamp
  -h,  --help               Show this help

Shared-service ops sit on top of the bsec lifecycle commands —
`-k git` maps to `bsec gitserver down`, `-s git` to `bsec gitserver
up`, `and` → `bsec android` (the shared adb-reverse supervisor),
likewise `dk` → `bsec docker`. The `tg` and `sms` services are
env-scope: a host window on bare-metal envs, the blue-telegram-<env>
/ blue-sms-<env> container (`bsec telegram|smsclient --env`) when
dockerized — both opt-in per env (tg needs a bot token; sms an
<env>.sms-client.yaml config or an env_services member).

Bare launch (no ops) boots the env set — voice, agent, sidecar,
secagent, client, docker containers + shared stt/sidecar ensure —
then attaches tailscale when --ts-port is set. The env's
agent_config.yaml `env_services` list replaces that built-in set
(same tokens the -s lists take — shared members like stt/and ride
UP with the env; env teardown stays shared-safe and never stops
them). Servers run detached
inside screen — attach with: screen -r $SESSION
(or, daemon backend: tail -f ~/.cache/blue-director/logs/$SESSION-*.log)
"""


class CliMixin:
    # ------------------------------------------------------------------
    # Parsing accumulators + validation (the ops CLI state)
    # ------------------------------------------------------------------
    def ops_any(self):
        return bool(
            self.ops_kill_keys or self.ops_kill_groups
            or self.ops_restart_keys or self.ops_restart_groups
            or self.ops_start_keys or self.ops_start_groups
            or self.ops_build_keys or self.ops_build_groups)

    @staticmethod
    def _ops_add(lst, tok):
        if tok not in lst:
            lst.append(tok)

    def ops_list_add(self, action, csv):
        """Accumulate a comma-separated service list into
        ops_<action>_keys/_groups — groups stay tokens until
        --sidecar is final. STATUS keeps one flat list."""
        for tok in csv.replace(",", " ").split():
            if tok in GROUPS:
                if action == "STATUS":
                    self._ops_add(self.ops_status, tok)
                else:
                    self._ops_add(getattr(self, f"ops_{action.lower()}_groups"),
                                  tok)
                continue
            key = self.svc_lookup(tok)
            if not key:
                die(f"{csv}: unknown service '{tok}' "
                    f"(known: {self.svc_known_list()}, env, shared, all)")
            if action == "STATUS":
                self._ops_add(self.ops_status, key)
            else:
                self._ops_add(getattr(self, f"ops_{action.lower()}_keys"),
                              key)

    # -p web=5177,vo=8765 — per-service port assignment
    # (keys/aliases/roles).
    def parse_ports(self, csv):
        for pair in csv.replace(",", " ").split():
            tok, _, port = pair.partition("=")
            key = self.svc_lookup(tok)
            if not key:
                die(f"-p: unknown service '{tok}' "
                    f"(known: {self.svc_known_list()})")
            attr = self.svc_field(key, "port")
            if not attr:
                die(f"-p: '{tok}' has no port")
            if not self.is_port(port):
                die(f"-p: invalid port '{port}' in '{pair}' "
                    f"(expected 1-65535)")
            setattr(self, attr, int(port))

    def validate_options(self):
        # Attach is exclusive — it execs screen/tail and never runs ops.
        if self.attach is not None and (self.ops_any() or self.ops_status
                                        or self.status_implicit_all == 1):
            die("--attach|-x can't be combined with service ops "
                "(-s/-b/-r/-k/-S)")
        ports = [self.voice_port, self.agent_port, self.sidecar_port,
                 self.secagent_port, self.client_port,
                 self.stt_port, self.sms_port]
        if self.ts_port:
            ports.append(self.ts_port)
        for p in ports:
            if not self.is_port(p):
                die(f"Invalid port '{p}' (expected 1-65535)")
        # Voice is an optional satellite — RUN_STT stands on its own.

        # The secretary home holds the runtime state and becomes the
        # servers' cwd; configs live in ~/.config/blue-director/.
        if not self.home_dir:
            self.home_dir = f"{self.root}/secretary-home"
        # `cd && pwd` semantics — absolute logical path, symlinks kept
        # (/tmp stays /tmp on macOS); the die message names the value
        # the user passed, like bash.
        given = self.home_dir
        self.home_dir = os.path.abspath(self.home_dir)
        if not os.path.isdir(self.home_dir):
            die(f"--home not found: {given}")
        self.ports_dir = f"{self.home}/.cache/blue-director/screen-sessions"

        if self.env:
            if self.env == "e2e":
                self.env = "dev_e2e"
            if not re.fullmatch(r"[A-Za-z0-9_-]+", self.env):
                die(f"Invalid --env '{self.env}' "
                    f"(allowed: A-Z a-z 0-9 _ -)")
            self.session = f"bluebutton-{self.env}"
        if self.supervisor:
            if self.supervisor not in ("auto", "screen", "daemon"):
                die(f"Invalid --supervisor '{self.supervisor}' "
                    f"(expected auto|screen|daemon)")
            # Exported: the port-keeper launcher honours the same
            # choice.
            self.environ["SCREEN_STACK_BACKEND"] = self.supervisor
            self.environ.pop("SCREEN_STACK_BACKEND_RESOLVED", None)
            self.backend_resolved = ""
        if self.sidecar_mode not in ("shared", "private"):
            die(f"Invalid --sidecar '{self.sidecar_mode}' "
                f"(expected shared|private)")
        if self.client_web not in ("dev", "preview", "caddy"):
            die(f"Invalid --web-server '{self.client_web}' "
                f"(expected dev|preview|caddy)")

    # Validate repos/dirs only when the work ahead needs them.
    def validate_dirs(self, wants):
        needs_sidecar = needs_pkeeper = False
        for svc in wants:
            if svc in ("sidecar", "secagent"):
                needs_sidecar = True
            elif svc in ("env", "shared", "all"):
                needs_sidecar = needs_pkeeper = True
            elif svc == "tail":
                pass  # pure tailscaled control — no repos needed
            else:
                needs_pkeeper = True
        if needs_sidecar and not os.path.isdir(self.sidecar_dir):
            die(f"sidecar repo not found: {self.sidecar_dir}")
        if needs_sidecar and self.single_user == 0:
            self._pin_sidecar_python()
        # Only needed when we may have to start the keeper ourselves.
        if (needs_pkeeper and not os.path.isdir(self.pkeeper_dir)
                and not self.shared_service_healthy(
                    f"http://127.0.0.1:{self.pkeeper_port}/healthz")):
            die(f"port-keeper repo not found: {self.pkeeper_dir}")

    # Multi-user envs spawn `<sidecar>/.venv/bin/*-acp` AS the agent OS
    # users — the venv's interpreter must be world-executable. uv
    # prefers managed pythons under ~/.local/share/uv, which sits in
    # the launcher's private home (0700): agent users die at the
    # shebang exec with rc=126 EACCES. `.python-version` normally pins
    # a VERSION, so every `uv run`/`uv sync` re-picks a managed one —
    # pinning an interpreter PATH there is the durable fix. Only
    # applies when the interpreter uv would choose is actually
    # unreachable (macOS homes are world-traversable → no-op there).
    def _pin_sidecar_python(self):
        resolved = self._uv_find([], self.sidecar_dir)
        if not resolved or self._world_exec(resolved):
            return
        spec = self._requires_python()
        found = self._uv_find(
            [spec], self.sidecar_dir,
            env_extra={"UV_PYTHON_PREFERENCE": "only-system"})
        # uv may answer with the venv's own interpreter (a "system"
        # pick) — canonicalize to the real binary so a venv recreate
        # can't loop the pin back into managed territory.
        found = os.path.realpath(found) if found else ""
        if not found or not self._world_exec(found):
            print(f"WARNING: multi-user env but no system python "
                  f"satisfying '{spec}' — spawned agents will get "
                  f"EACCES on {self.sidecar_dir}/.venv (install a "
                  f"system python or pin .python-version to one)")
            return
        pin = os.path.join(self.sidecar_dir, ".python-version")
        try:
            if open(pin).read().strip() == found:
                return
        except OSError:
            pass
        with open(pin, "w") as f:
            f.write(found + "\n")
        print(f"sidecar: pinned .python-version → {found} "
              f"(multi-user: agent users can't exec a python under "
              f"the launcher's private home)")

    def _uv_find(self, args, cwd, env_extra=None) -> str:
        proc = self.run(["uv", "python", "find", *args],
                        capture=True, cwd=cwd, env_extra=env_extra)
        return proc.stdout.strip() if proc.returncode == 0 else ""

    @staticmethod
    def _world_exec(path: str) -> bool:
        """Every component of `path` traversable + the file executable
        by 'other' — what spawned agent OS users need (they're not in
        the launcher's group)."""
        try:
            parts = [os.path.realpath(path)]
        except OSError:
            return False
        p = parts[0]
        while True:
            parts.append(p)
            parent = os.path.dirname(p)
            if parent == p:
                break
            p = parent
        for comp in parts:
            try:
                if not os.stat(comp).st_mode & 0o001:
                    return False
            except OSError:
                return False
        return True

    def _requires_python(self) -> str:
        """The sidecar project's requires-python (fallback '>=3') —
        the request uv resolves when picking a system interpreter."""
        try:
            import tomllib
            data = tomllib.loads(open(
                os.path.join(self.sidecar_dir, "pyproject.toml")).read())
            return data["project"]["requires-python"]
        except Exception:
            return ">=3"

    def print_version(self):
        v = self.repo_version_env(self.root)
        if not v:
            print("blue-director (no git checkout)")
            return 0
        vals = dict(re.findall(r"BLUE_REPO_(\w+)='([^']*)'", v))
        print(f"blue-director {vals.get('BRANCH', 'unknown')} "
              f"{vals.get('SHA', 'unknown')} "
              f"({vals.get('DATE', 'unknown')}) "
              f"dirty={vals.get('DIRTY', '?')}")
        return 0

    def list_services(self):
        print(f"{'key':<10} {'alias':<6} {'keeper role':<22} "
              f"{'scope':<8} {'health':<10} {'port var':<11} build")
        for r in SVC_TABLE:
            print(f"{r.key:<10} {r.alias or '-':<6} {r.role or '-':<22} "
                  f"{r.scope:<8} {r.health or '-':<10} "
                  f"{r.port_attr.upper() or '-':<11} {r.build or '-'}")
        print("\ngroups: env (this env) · shared (host-wide infra) · "
              "all — any key, alias or keeper role above addresses a "
              "service in -s/-b/-r/-k/-S lists")
        print("env group: agent_config.yaml env_services replaces the "
              "built-in set when the key is set")


# ----------------------------------------------------------------------
# Argv pre-pass — the bash sequential semantics typer can't express
# ----------------------------------------------------------------------

# `-S` greedily consumes the next argv as a service list only when it
# doesn't start with '-' — a bare `-S` is the whole-stack report.
def _preparse_status(argv):
    out, lists, bare = [], [], False
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in ("-S", "--status"):
            if i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                lists.append(argv[i + 1])
                i += 2
            else:
                bare = True
                i += 1
            continue
        out.append(tok)
        i += 1
    return out, lists, bare


# `-x` gets the same greedy-optional treatment: it consumes the next
# argv as the service token only when it doesn't start with '-' — a
# bare `-x` is the whole-session attach.
def _preparse_attach(argv):
    out = []
    attach = None  # None = no -x · "" = bare · str = service token
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in ("-x", "--attach"):
            if i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                attach = argv[i + 1]
                i += 2
            else:
                attach = ""
                i += 1
            continue
        out.append(tok)
        i += 1
    return out, attach


# -h/-v/-ls exit immediately when reached — sequential semantics, not
# "flag present anywhere" (a `-v` after an unknown option never runs).
_VALUE_OPTS = {
    "-e", "--env", "--environment", "-p", "--ports", "--sidecar-dir",
    "--pkeeper-dir", "--sidecar", "--home", "--ts-port", "--supervisor",
    "--web-server",
    "-s", "--start", "-b", "--build", "-r", "--restart",
    "-k", "--kill", "--stop",
}
_FLAG_OPTS = {
    "--single-user", "--multi-user", "--stt-reuse-only",
    "--no-seed-grants", "--reload",
    "--echo", "--preview", "--kill-window", "--pkeeper-reinstall",
    "--docker", "-br", "--browser", "-S", "--status",
}


def _early_meta(argv):
    """'version'|'list'|'help'|'' — like bash's immediate exits."""
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in ("-v", "--version"):
            return "version"
        if tok in ("-ls", "--list-services"):
            return "list"
        if tok in ("-h", "--help"):
            return "help"
        if tok in _VALUE_OPTS:
            i += 2
            continue
        if tok in _FLAG_OPTS:
            i += 1
            continue
        break  # unknown — let the real parser complain in order
    return ""


app = typer.Typer(
    name="blauncher",
    help="Blue Director env lifecycle launcher (the host window "
         "engine)",
    context_settings={"help_option_names": ["-h", "--help"],
                      "allow_extra_args": False,
                      "ignore_unknown_options": False},
    add_completion=False,
    pretty_exceptions_show_locals=False,
)


def _version_cb(value):
    if value:
        from blauncherlib import Launcher
        Launcher().print_version()
        raise typer.Exit()


@app.command()
def cli(
    env: Annotated[Optional[str], typer.Option(
        "-e", "--env", "--environment",
        help="Env label — session 'bluebutton-NAME'")] = None,
    ports: Annotated[Optional[str], typer.Option(
        "-p", "--ports", help="Per-service SVC=PORT[,SVC=PORT...]")] = None,
    sidecar_dir: Annotated[Optional[str], typer.Option(
        "--sidecar-dir", help="blue-agent repo")] = None,
    pkeeper_dir: Annotated[Optional[str], typer.Option(
        "--pkeeper-dir", help="port-keeper repo")] = None,
    sidecar: Annotated[Optional[str], typer.Option(
        "--sidecar", help="shared|private (default private)")] = None,
    home: Annotated[Optional[str], typer.Option(
        "--home", help="Secretary home dir")] = None,
    single_user: Annotated[bool, typer.Option(
        "--single-user",
        help="Run as the current user (host-single mode)")] = False,
    multi_user: Annotated[bool, typer.Option(
        "--multi-user",
        help="Isolated OS accounts (host-multi mode) — undoes the "
        "Linux host-single default")] = False,
    stt_reuse_only: Annotated[bool, typer.Option(
        "--stt-reuse-only")] = False,
    no_seed_grants: Annotated[bool, typer.Option(
        "--no-seed-grants")] = False,
    ts_port: Annotated[Optional[str], typer.Option(
        "--ts-port", help="Tailscale Serve https port")] = None,
    reload_: Annotated[bool, typer.Option(
        "--reload", help="Pass --reload to the uvicorn servers")] = False,
    echo: Annotated[bool, typer.Option(
        "--echo", help="Secretary echo backend")] = False,
    preview: Annotated[bool, typer.Option(
        "--preview", help="Client serves the built bundle")] = False,
    web_server: Annotated[Optional[str], typer.Option(
        "--web-server",
        help="Client window server: dev|preview|caddy")] = None,
    kill_window: Annotated[bool, typer.Option(
        "--kill-window", help="-k removes the window shell too")] = False,
    pkeeper_reinstall: Annotated[bool, typer.Option(
        "--pkeeper-reinstall")] = False,
    docker: Annotated[bool, typer.Option(
        "--docker", help="Deprecated — docker runtimes are auto-detected")] = False,
    # -x/--attach never reaches this parser — _preparse_attach strips
    # it (and its optional service token) like -S's list.
    browser: Annotated[bool, typer.Option(
        "-br", "--browser", help="Open the client in a browser")] = False,
    supervisor: Annotated[Optional[str], typer.Option(
        "--supervisor", help="auto|screen|daemon")] = None,
    version: Annotated[bool, typer.Option(
        "-v", "--version", is_eager=True, callback=_version_cb)] = False,
    start: Annotated[Optional[List[str]], typer.Option(
        "-s", "--start", help="Start services in LIST")] = None,
    build: Annotated[Optional[List[str]], typer.Option(
        "-b", "--build", help="Build services in LIST")] = None,
    restart: Annotated[Optional[List[str]], typer.Option(
        "-r", "--restart", help="Restart services in LIST")] = None,
    kill: Annotated[Optional[List[str]], typer.Option(
        "-k", "--kill", "--stop", help="Stop services in LIST")] = None,
) -> "Options":
    return Options(**locals())


@dataclass
class Options:
    env: Optional[str] = None
    ports: Optional[str] = None
    sidecar_dir: Optional[str] = None
    pkeeper_dir: Optional[str] = None
    sidecar: Optional[str] = None
    home: Optional[str] = None
    single_user: bool = False
    multi_user: bool = False
    stt_reuse_only: bool = False
    no_seed_grants: bool = False
    ts_port: Optional[str] = None
    reload_: bool = False
    echo: bool = False
    preview: bool = False
    web_server: Optional[str] = None
    kill_window: bool = False
    pkeeper_reinstall: bool = False
    docker: bool = False
    # Set by main() from _preparse_attach — None = no -x, "" = bare,
    # str = the service token to attach/follow.
    attach: Optional[str] = None
    browser: bool = False
    supervisor: Optional[str] = None
    version: bool = False
    start: Optional[List[str]] = None
    build: Optional[List[str]] = None
    restart: Optional[List[str]] = None
    kill: Optional[List[str]] = None


def apply_options(l, opts: Options, status_lists: List[str],
                  status_bare: bool):
    """parsed CLI → launcher state — the parse_args assignments."""
    if opts.env is not None:
        l.env = opts.env
    if opts.ports is not None:
        l.parse_ports(opts.ports)
    if opts.sidecar_dir is not None:
        l.sidecar_dir = opts.sidecar_dir
    if opts.pkeeper_dir is not None:
        l.pkeeper_dir = opts.pkeeper_dir
    if opts.sidecar is not None:
        l.sidecar_mode = opts.sidecar
    if opts.home is not None:
        l.home_dir = opts.home
        l.home_explicit = True
    if opts.single_user:
        l.single_user = 1
    if opts.multi_user:
        l.single_user = 0
    if opts.stt_reuse_only:
        l.stt_reuse_only = 1
    if opts.no_seed_grants:
        l.seed_grants_flag = 0
    if opts.ts_port is not None:
        l.ts_port = opts.ts_port
    if opts.reload_:
        l.reload = 1
    if opts.echo:
        l.echo = 1
    if opts.preview:
        if opts.web_server and opts.web_server != "preview":
            die(f"--preview conflicts with --web-server "
                f"'{opts.web_server}'")
        l.client_web = "preview"
    if opts.web_server:
        l.client_web = opts.web_server
    if opts.kill_window:
        l.kill_window = 1
    if opts.pkeeper_reinstall:
        l.pk_reinstall = 1
    if opts.attach is not None:
        if opts.attach == "":
            l.attach = ""
        else:
            key = l.svc_lookup(opts.attach)
            if not key:
                die(f"-x: unknown service '{opts.attach}' "
                    f"(known: {l.svc_known_list()})")
            l.attach = key
    if opts.browser:
        l.open_browser_flag = 1
    if opts.supervisor is not None:
        l.supervisor = opts.supervisor
    for csv in opts.start or []:
        l.ops_list_add("START", csv)
    for csv in opts.build or []:
        l.ops_list_add("BUILD", csv)
    for csv in opts.restart or []:
        l.ops_list_add("RESTART", csv)
    for csv in opts.kill or []:
        l.ops_list_add("KILL", csv)
    for csv in status_lists:
        l.ops_list_add("STATUS", csv)
    if status_bare:
        l.status_implicit_all = 1


def print_usage(prog, argv):
    # $SESSION/$ROOT substitute as bash's usage() does — session follows
    # any -e parsed before the -h.
    env = ""
    for i, tok in enumerate(argv):
        if tok in ("-e", "--env", "--environment") and i + 1 < len(argv):
            env = argv[i + 1]
    session = f"bluebutton-{env}" if env else "bluebutton"
    from .state import ROOT
    print(f"Usage: {prog} [options]")
    print("\n" + USAGE_TEXT.replace("$SESSION", session)
          .replace("$ROOT", str(ROOT)))


def main(argv=None):
    """Entry point — returns a process exit code."""
    if argv is None:
        argv = sys.argv[1:]
    from blauncherlib import Launcher
    prog = os.path.basename(sys.argv[0]) or "blauncher"
    argv, status_lists, status_bare = _preparse_status(argv)
    argv, attach_svc = _preparse_attach(argv)
    meta = _early_meta(argv)
    try:
        if meta == "version":
            return Launcher().print_version()
        if meta == "list":
            Launcher().list_services()
            return 0
        if meta == "help":
            print_usage(prog, argv)
            return 0
        opts = app(args=argv, standalone_mode=False, prog_name=prog)
        opts.attach = attach_svc
    except UsageError as e:
        e.show()
        return 1
    except typer.Exit as e:
        return e.exit_code
    except ClickException as e:
        e.show()
        return 1
    launcher = Launcher()
    try:
        apply_options(launcher, opts, status_lists, status_bare)
        return launcher.main()
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        # LaunchError carries an exit code and already reported itself
        # via die(); OSError covers exec/fork failures.
        code = getattr(e, "code", None)
        if code is None:
            print(f"{e}", file=sys.stderr)
            return 1
        return code
