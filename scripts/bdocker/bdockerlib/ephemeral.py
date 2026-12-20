"""Ephemeral (keeper-allocated) envs — `bdocker env`, reachable from the
`blue env` front door (the retired `bdev` shim aliases here).

    bdocker env up [--ttl 24h] [--home DIR] [-br] [--echo]
    bdocker env status
    bdocker env down
    bdocker env list

`up` asks the shared Port Keeper for a throwaway env (``env create
blue-director``): the keeper names it ``dev-<hex>``, allocates its role
ports in a fresh chunk and returns a minter key scoped to that env. The
key and env name are kept per worktree in ``<repo>/.bdocker-env/
state.json`` (0600) so `down` can release it. Port Keeper is reached over
HTTP only (a ``pkeeper`` shim first on PATH) and is never started; the
shared STT is reuse-only. `down` stops the env's containers and windows,
releases the keeper env, and removes its per-env configs and compose
render — the secretary home (default ``<repo>/.bdocker-home``) is kept.
Fixed envs (dev/beta) are never touched.
"""
from __future__ import annotations

import re
import shutil
import time
from pathlib import Path

from . import config, envs, paths
from .keeper import Keeper, KeeperError
from .lifecycle import Options, Stack, StackError, say, warn
from .runner import Runner

ROLE_PORTS = ("voice-server", "blue-director", "blue-agent-secretary",
              "blue-web-client", "blue-agent")


def ttl_seconds(text: str | None) -> int | None:
    if not text:
        return None
    m = re.fullmatch(r"(\d+)([smhd]?)", text.strip())
    if not m:
        raise ValueError(f"invalid --ttl '{text}' (e.g. 24h, 90m, 2d, 3600)")
    n, unit = int(m.group(1)), m.group(2) or "s"
    return n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]


def _require_keeper(keeper: Keeper) -> None:
    if not keeper.reachable():
        host, port = keeper.address()
        raise StackError(
            f"Port Keeper unreachable on {host}:{port} — it is a shared "
            "service; ask its owner to start it (bdocker env never starts it)")


def _stack(spec, opts: Options, runner, keeper) -> Stack:
    opts.stt_reuse_only = True
    opts.seed_grants = False          # the keeper seeded the env's grants
    opts.keeper_start_allowed = False
    return Stack(spec, opts, runner=runner, keeper=keeper)


def up(*, ttl: str | None = None, home: str | None = None, opts: Options | None = None,
       runner: Runner | None = None, keeper: Keeper | None = None,
       repo: Path = paths.REPO) -> int:
    opts = opts or Options()
    runner = runner or Runner(dry_run=False)
    keeper = keeper or Keeper()
    _require_keeper(keeper)
    envs.install_shim(repo)
    state = envs.load_ephemeral(repo)
    if state is not None:
        if keeper.env_get(state["env"]) is not None:
            say(f"bdocker: reusing env {paths.GROUP}/{state['env']}")
            if home and Path(home).expanduser().resolve() != Path(state["home"]):
                raise StackError(f"env {state['env']} runs with home {state['home']} — "
                                 "`bdocker env down` first to change it")
        else:
            warn(f"env {state['env']} is gone (released or expired) — creating a new one")
            _drop_env_files(state["env"])
            state = None
    if state is None:
        created = keeper.env_create(ttl_seconds(ttl))
        name = envs.validate_name(created["env"])
        if name in envs.FIXED:
            raise StackError(f"keeper returned fixed env name {name!r} — refusing")
        h = Path(home).expanduser().resolve() if home else envs.default_ephemeral_home(repo).resolve()
        state = {
            "env": name, "minter_key": created["minter_key"],
            "expires_at": created.get("expires_at"), "home": str(h),
            "ports": {r: p for r, p in (created.get("ports") or {}).items() if r in ROLE_PORTS},
        }
        envs.save_ephemeral(state, repo)
        say(f"bdocker: env {paths.GROUP}/{name} created (expires "
            f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(state['expires_at'] or 0))})")
    spec = envs.ephemeral_spec(state, repo)
    for path, created in config.seed(spec.name, spec.home):
        if created:
            say(f"seeded {path}")
    stack = _stack(spec, opts, runner, keeper)
    rc = stack.up()
    if rc == 0:
        say(f"bdocker: {spec.name} up — `bdocker env down` releases it")
    return rc


def _drop_env_files(name: str) -> None:
    if name in envs.FIXED:
        return
    for f in paths.env_config_files(name):
        f.unlink(missing_ok=True)
    proj = paths.docker_project_dir(name)
    if proj.is_dir():
        shutil.rmtree(proj)
    # Per-env seeds hold the env's frozen keeper credentials — dead
    # secrets once the env is released (bsec regenerates them on up).
    for seed in (paths.config_dir() / "docker").glob(f"seed-*-{name}"):
        if seed.is_dir() and seed.name.endswith(f"-{name}"):
            shutil.rmtree(seed)
    envs.forget_up(name)
    (paths.state_dir() / f"{name}.host-view.agent_config.yaml").unlink(missing_ok=True)


def down(*, volumes: bool = False, runner: Runner | None = None,
         keeper: Keeper | None = None, repo: Path = paths.REPO) -> int:
    """Stop + release. ``volumes`` also removes the env's named volumes
    (explicit — destructive cleanup is never implicit)."""
    state = envs.load_ephemeral(repo)
    if state is None:
        raise StackError(f"no ephemeral env for this worktree ({envs.ephemeral_root(repo)})")
    runner = runner or Runner()
    keeper = keeper or Keeper()
    spec = envs.ephemeral_spec(state, repo)
    envs.install_shim(repo)
    stack = _stack(spec, Options(), runner, keeper)
    rc = 0
    try:
        keys, groups = stack.expand(["env"])
        rc = stack.stop(keys, groups)
    except StackError as e:
        warn(f"teardown: {e}")
        rc = 1
    if rc:
        warn("stack teardown reported errors — continuing with release")
    leftovers = stack.env_volumes()
    if leftovers and volumes:
        if runner.run(["docker", "volume", "rm", *leftovers]).returncode == 0:
            say(f"removed volumes: {', '.join(leftovers)}")
        else:
            rc = 1
    elif leftovers:
        say(f"kept volumes (env-unique, now orphaned): {', '.join(leftovers)}\n"
            f"  remove: docker volume rm {' '.join(leftovers)}   "
            "(or next time: bdocker env down --volumes)")
    if runner.dry_run:
        say(f"+ release {paths.GROUP}/{spec.name}; remove its configs and state")
        return rc
    if keeper.env_release(spec.name, state["minter_key"]):
        say(f"bdocker: env {paths.GROUP}/{spec.name} released")
    else:
        say(f"bdocker: env {paths.GROUP}/{spec.name} already gone (expired or released)")
    _drop_env_files(spec.name)
    shutil.rmtree(envs.ephemeral_root(repo), ignore_errors=True)
    return 0


def status(*, runner: Runner | None = None, keeper: Keeper | None = None,
           repo: Path = paths.REPO) -> int:
    state = envs.load_ephemeral(repo)
    if state is None:
        raise StackError("no ephemeral env for this worktree — `bdocker env up`")
    keeper = keeper or Keeper()
    if keeper.reachable() and keeper.env_get(state["env"]) is None:
        warn(f"env {state['env']} is gone (expired or released) — `bdocker env down` cleans up")
    spec = envs.ephemeral_spec(state, repo)
    return _stack(spec, Options(), runner or Runner(), keeper).status()


def list_envs(*, keeper: Keeper | None = None, repo: Path = paths.REPO) -> int:
    keeper = keeper or Keeper()
    _require_keeper(keeper)
    mine = (envs.load_ephemeral(repo) or {}).get("env")
    rows = keeper.env_list()
    if not rows:
        say("no ephemeral envs")
    for e in rows:
        exp = e.get("expires_at")
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(exp)) if exp else "?"
        say(f"{e.get('env')}\texpires {when}{'\t(this worktree)' if e.get('env') == mine else ''}")
    return 0


__all__ = ["up", "down", "status", "list_envs", "ttl_seconds", "KeeperError"]
