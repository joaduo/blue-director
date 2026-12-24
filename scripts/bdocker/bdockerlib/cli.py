"""bdocker — Docker-first lifecycle for Blue Director environments.

Usage: bdocker [OPTIONS] [ACTION] [ARGS]

Actions (default: up):
  up                 start shared prerequisites, then the env, in dependency order
                     (docker-single envs: build/provision/boot the fat container)
  down               stop the env (containers + host windows; shared infra stays)
                     (docker-single envs: kill the inner stack + docker rm)
  status             health, ports, owners, containers and drift (same as -S)
  doctor [--static]  validate config + detect drift; one remediation per failure
  logs [LIST]        docker logs (--tail N, -f) / host window hints
                     (docker-single envs: the inner window logs; one
                     service token at a time)
  init               seed <env>.agent_config.yaml + <env>.config.yaml when absent
                     (--docker-single seeds the env_mode: docker-single shape)
  env up|down|status|list   ephemeral keeper-allocated envs (--ttl, --home;
                     down --volumes also drops the env's named volumes)

docker-single actions (envs declaring agent.env_mode: docker-single):
  build  image · smoke|smoke-multi  lane gates · reload  in-place restart ·
  reset  fresh container · clean  down + image + volumes ·
  shell|exec  into the container

Service ops (blauncher-compatible; LIST = keys/aliases/roles or
env|shared|all, comma-separated):
  -s LIST start · -r LIST restart · -k/--stop LIST stop · -b LIST build · -S [LIST] status

The config decides the mode (bdockerlib/modes.py): `agent.env_mode:
docker-single` → the fat container; any `runtime: docker` → docker-multi
(compose + host windows); isolated accounts (agent.secretary.user /
agent_users) → host-multi; otherwise host-single. Both host modes
delegate the whole env to `scripts/blauncher` with the real config.

Services: pkeeper(pk) stt gitserver(git) android(and) sidecar(wk)
smsclient(sms) telegram(tg) secagent(sec) director(dr) workers(dk)
voice(vo) client(web) tail(tailscale). The `env` group comes from
agent_config.yaml's `env_services` when set.
Docker owns director/secagent/workers/gitserver/sms/tg; STT, voice, web
and Port Keeper stay on the host; `tail` is the env's Tailscale
Serve publication (control service, no process). See
scripts/bdocker/README.md.
"""
from __future__ import annotations

import os
import subprocess
import sys

import typer

try:
    from typer import _click as click  # Typer 0.27+ vendors Click
except ImportError:  # pragma: no cover
    import click

from . import (config, doctor, dockersingle, envs, ephemeral, hostenv,
               modes, paths, services)
from .keeper import Keeper
from .lifecycle import Options, Stack, StackError, say, warn
from .runner import Runner

ACTIONS = ("up", "down", "status", "doctor", "logs", "init", "env") \
    + dockersingle.ACTIONS
ENV_ACTIONS = ("up", "down", "status", "list")


def preparse_status(argv: list[str]) -> tuple[list[str], list[str], bool]:
    """-S/--status takes an optional LIST (Typer can't express that) —
    consume the next token unless it is an option or an action word."""
    rest, lists, bare = [], [], False
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in ("-S", "--status"):
            nxt = argv[i + 1] if i + 1 < len(argv) else None
            if nxt is not None and not nxt.startswith("-") and nxt not in ACTIONS:
                lists.append(nxt)
                i += 2
                continue
            bare = True
        else:
            rest.append(tok)
        i += 1
    return rest, lists, bare


def version_string(repo=paths.REPO) -> str:
    def git(*a):
        try:
            return subprocess.run(["git", "-C", str(repo), *a], capture_output=True,
                                  text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    sha = git("rev-parse", "--short", "HEAD")
    if not sha:
        return "bdocker (no git checkout)"
    branch = git("rev-parse", "--abbrev-ref", "HEAD") or "unknown"
    dirty = "1" if git("status", "--porcelain", "--untracked-files=no") else "0"
    return f"bdocker blue-director {branch} {sha} dirty={dirty}"


def parse_ports(values) -> dict:
    out = {}
    for item in services.split_list(values):
        svc, sep, port = item.partition("=")
        if not sep or not port.isdigit() or not 0 < int(port) < 65536:
            raise StackError(f"-p: expected SVC=PORT, got '{item}'")
        key = services.lookup(svc)
        if not services.BY_KEY[key].role or key in ("pkeeper", "workers"):
            raise StackError(f"-p: '{svc}' has no overridable port")
        out[key] = int(port)
    return out


app = typer.Typer(add_completion=False, pretty_exceptions_enable=False,
                  context_settings={"help_option_names": ["-h", "--help"]})


@app.command(help=__doc__)
def cli(
    action: str = typer.Argument(None, help="up|down|status|doctor|logs|init|env|"
                                            "docker-single: build|smoke|smoke-multi|"
                                            "reload|reset|clean|shell|exec"),
    args: list[str] = typer.Argument(None, help="action arguments"),
    env: str = typer.Option("", "-e", "--env", "--environment",
                            help="Env name: dev | beta | custom (default $BLUEDIRECTOR_ENV or dev)"),
    home: str = typer.Option("", "--home", help="Secretary home (must match agent.secretary.user.path)"),
    ports: list[str] = typer.Option([], "-p", "--ports", help="SVC=PORT[,SVC=PORT...] overrides"),
    single_user: bool = typer.Option(False, "--single-user",
                                     help="host-single lane override (host envs only)"),
    multi_user: bool = typer.Option(False, "--multi-user",
                                    help="host-multi lane override (host envs only)"),
    stt_reuse_only: bool = typer.Option(False, "--stt-reuse-only",
                                        help="Use the shared STT only if it already answers; never start it"),
    no_seed_grants: bool = typer.Option(False, "--no-seed-grants", help="Skip keeper grant seeding (host windows)"),
    preview: bool = typer.Option(False, "--preview",
                               help="Client serves the built bundle (host windows)"),
    kill_window: bool = typer.Option(False, "--kill-window",
                                     help="-k removes the window shell too (host windows)"),
    pkeeper_reinstall: bool = typer.Option(False, "--pkeeper-reinstall",
                                           help="Reinstall the pkeeper package+shim from the env's checkout"),
    ts_port: str = typer.Option("", "--ts-port", help="Publish host services through Tailscale Serve"),
    tailscale: bool = typer.Option(True, "--tailscale/--no-tailscale",
                                   help="Publish the env on the tailnet as part of bring-up "
                                        "(fixed envs default on: beta :443, dev :8443)"),
    reload: bool = typer.Option(False, "--reload", help="uvicorn --reload for host servers"),
    echo: bool = typer.Option(False, "--echo", help="Director echo backend (deterministic, agent-free)"),
    browser: bool = typer.Option(False, "-br", "--browser", help="Open the web client once healthy"),
    supervisor: str = typer.Option("", "--supervisor", help="auto|screen|daemon — host windows only"),
    sidecar: str = typer.Option("", "--sidecar", hidden=True),
    attach: bool = typer.Option(False, "-x", "--attach", help="Attach to the env's host screen session"),
    start: list[str] = typer.Option([], "-s", "--start", help="Start LIST"),
    build: list[str] = typer.Option([], "-b", "--build", help="Build LIST (images / web bundle) and relaunch"),
    restart: list[str] = typer.Option([], "-r", "--restart", help="Restart LIST (recreates on config drift)"),
    kill: list[str] = typer.Option([], "-k", "--kill", "--stop", help="Stop LIST; `env` = whole env, `all` adds owned shared infra"),
    ttl: str = typer.Option("", "--ttl", help="env up: lifetime (24h, 90m, 2d)"),
    tail: int = typer.Option(200, "--tail", help="logs: lines per container"),
    follow: bool = typer.Option(False, "-f", "--follow", help="logs: stream"),
    static: bool = typer.Option(False, "--static", help="doctor: config checks only (no daemons)"),
    volumes: bool = typer.Option(False, "--volumes", help="env down: also remove the env's named volumes"),
    multi: bool = typer.Option(False, "--multi", help="docker-single: provision the host-multi inner lane (overrides docker_single.inner_users)"),
    context: str = typer.Option("", "--context", help="docker-single: docker context (default: the active one)"),
    docker_single: bool = typer.Option(False, "--docker-single",
                                       help="init: seed an agent.env_mode: docker-single config"),
    dry_run: bool = typer.Option(False, "-n", "--dry-run", help="Print mutating commands instead of running them"),
    verbose: bool = typer.Option(False, "--verbose", help="Echo every command"),
    version: bool = typer.Option(False, "-v", "--version", help="Print the checkout version stamp"),
):
    return dict(locals())


def build_spec(name: str, home: str | None) -> envs.EnvSpec:
    envs.validate_name(name)
    kind = envs.classify(name)
    if kind == "ephemeral":
        state = envs.load_ephemeral()
        if state and state["env"] == name:
            return envs.ephemeral_spec(state)
        raise StackError(f"{name} is an ephemeral env not owned by this worktree — "
                         "use `bdocker env status|down` from the worktree that created it")
    try:
        cfg = config.load(paths.env_config_files(name)[0])
    except ValueError as e:
        raise StackError(str(e)) from e
    h, explicit = envs.resolve_home(name, home, cfg)
    return envs.EnvSpec(name=name, kind=kind, home=h, home_explicit=explicit)


def preflight(spec: envs.EnvSpec, keys) -> None:
    """Block docker-env ops on static config failures (exact remedies)."""
    if not any(services.BY_KEY[k].scope == "env" and services.BY_KEY[k].runtime == "docker"
               for k in keys):
        return
    checks = doctor.static_checks(spec)
    bad = doctor.blocking(checks)
    if bad:
        doctor.report(bad)
        raise StackError(f"env {spec.name}: configuration not ready for Docker-first launch")


def run(o: dict, status_lists: list[str], status_bare: bool) -> int:
    if o["version"]:
        say(version_string())
        return 0
    runner = Runner(dry_run=o["dry_run"], verbose=o["verbose"])
    opts = Options(echo=o["echo"], reload=o["reload"], browser=o["browser"],
                   stt_reuse_only=o["stt_reuse_only"], seed_grants=not o["no_seed_grants"],
                   ts_port=o["ts_port"], supervisor=o["supervisor"],
                   port_overrides=parse_ports(o["ports"]), tail=o["tail"], follow=o["follow"],
                   sidecar=o["sidecar"], preview=o["preview"],
                   kill_window=o["kill_window"],
                   pkeeper_reinstall=o["pkeeper_reinstall"])
    action = o["action"]
    args = list(o["args"] or [])
    if action and action not in ACTIONS:
        raise StackError(f"unknown action '{action}' (expected {'|'.join(ACTIONS)})")

    if action == "env":
        sub = args[0] if args else "status"
        if sub not in ENV_ACTIONS:
            raise StackError(f"unknown env action '{sub}' (expected {'|'.join(ENV_ACTIONS)})")
        if sub == "up":
            # Ephemeral envs stay unpublished unless --ts-port is passed
            # explicitly — they need a manual port decision.
            opts.ts_port = envs.resolve_ts_port("", "ephemeral", o["ts_port"],
                                                o["tailscale"])
            return ephemeral.up(ttl=o["ttl"] or None, home=o["home"] or None,
                                opts=opts, runner=runner)
        if sub == "down":
            return ephemeral.down(volumes=o["volumes"], runner=runner)
        if sub == "list":
            return ephemeral.list_envs()
        return ephemeral.status(runner=runner)

    name = o["env"] or os.environ.get("BLUEDIRECTOR_ENV", "").strip() or "dev"
    if action == "init":
        if envs.classify(name) == "ephemeral":
            raise StackError("ephemeral env configs are seeded by `bdocker env up`")
        envs.validate_name(name)
        h = envs.resolve_home(name, o["home"] or None, None)[0]
        for path, created in config.seed(name, h,
                                         docker_single=o["docker_single"]):
            say(f"{'seeded' if created else 'exists, untouched:'} {path}")
        return 0

    spec = build_spec(name, o["home"] or None)
    try:
        cfg = config.load(spec.agent_config) or {}
    except ValueError as e:
        raise StackError(str(e)) from e
    try:
        mode = modes.resolve_mode(cfg)
    except ValueError as e:
        raise StackError(f"{e} — in {spec.agent_config}") from e
    if mode == "docker-single":
        return dockersingle.run(spec, cfg, o, status_lists, status_bare,
                                runner, Keeper(), opts.port_overrides)
    if action and action in dockersingle.ACTIONS:
        raise StackError(
            f"'{action}' is a docker-single command — env {name} doesn't "
            f"declare `agent.env_mode: docker-single` in {spec.agent_config}")
    for flag in ("multi", "context"):
        if o.get(flag):
            warn(f"--{flag} only applies to docker-single envs — ignored")
    # Tailscale is part of bring-up: --ts-port wins, then the env's
    # `bdocker.tailscale` config, then fixed envs' default https port;
    # Linux host envs publish on :443 by default (a headless host env
    # is a tailnet server). Custom/ephemeral elsewhere stay unpublished.
    bopts = config.bdocker_options(cfg)
    opts.ts_port = envs.resolve_ts_port(
        spec.name, spec.kind, o["ts_port"], o["tailscale"],
        config_value=bopts.get("tailscale"),
        host_env=mode in ("host-single", "host-multi"))
    if spec.kind == "ephemeral":
        opts.stt_reuse_only = True
        opts.keeper_start_allowed = False
    ops_mutate = any(o[k] for k in ("start", "build", "restart"))
    read_only = action in ("doctor", "logs", "down", "status") or (
        action is None and not ops_mutate and bool(o["kill"] or status_lists or status_bare)
    ) or runner.dry_run
    if mode in ("host-single", "host-multi"):
        # The whole env delegates to the host window launcher with the
        # real config — bdocker stays the surface.
        return hostenv.run(spec, cfg, mode, o, args, status_lists,
                           status_bare, opts, runner, Keeper(), read_only)
    if o["single_user"]:
        warn("--single-user is implied (bdocker always runs as the invoking user)")
    if o["multi_user"]:
        warn("--multi-user is implied — the config decides the env mode")
    if o["sidecar"]:
        warn("--sidecar is host-sidecar terminology and does not apply to Docker workers — ignored")
    stack = Stack(spec, opts, runner=runner, keeper=Keeper(), cfg=cfg)
    stack.read_only = read_only

    if action == "doctor":
        checks = doctor.static_checks(spec)
        if not o["static"]:
            checks += doctor.live_checks(stack)
        return doctor.report(checks)
    if o["attach"]:
        return stack.attach()
    if action == "logs":
        keys = stack.expand(args)[0] if args else stack.default_keys()
        return stack.logs(keys)
    if action == "down":
        keys, groups = stack.expand(["env"])
        return stack.stop(keys, groups)
    if action == "status":
        return stack.status(stack.expand(args)[0] if args else None)

    ops = any(o[k] for k in ("start", "build", "restart", "kill")) or status_lists or status_bare
    if not ops:   # default / `up`
        keys = stack.select(args) if args else stack.default_keys()
        preflight(spec, keys)
        return stack.up(keys)

    rc = 0
    if o["kill"]:
        keys, groups = stack.expand(o["kill"])
        rc |= stack.stop(keys, groups, explicit=services.explicit(o["kill"]))
    if o["restart"]:
        keys = stack.select(o["restart"])
        preflight(spec, keys)
        rc |= stack.restart(keys)
    if o["build"]:
        keys = stack.select(o["build"])
        preflight(spec, keys)
        rc |= stack.build(keys)
    if o["start"]:
        keys = stack.select(o["start"])
        preflight(spec, keys)
        rc |= stack.start(keys)
        if o["browser"]:
            stack.open_browser()
    if status_lists or status_bare:
        keys = stack.expand(status_lists)[0] if status_lists else None
        rc |= stack.status(keys)
    return 1 if rc else 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    argv, status_lists, status_bare = preparse_status(argv)
    try:
        o = app(args=argv, standalone_mode=False, prog_name="bdocker")
    except click.exceptions.UsageError as e:
        e.show()
        return 2
    except click.exceptions.Exit as e:
        return e.exit_code
    except typer.Exit as e:
        return e.exit_code
    except click.exceptions.ClickException as e:
        e.show()
        return 1
    if not isinstance(o, dict):   # --help printed
        return 0
    try:
        return run(o, status_lists, status_bare)
    except (StackError, services.ServiceError, envs.EnvError, ValueError) as e:
        print(f"bdocker: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
