"""Config validation + drift detection — one exact remediation per failure.

``static_checks`` needs no daemons (the installer's --check runs it);
``live_checks`` probes Docker, Port Keeper, ports and containers.
Nothing here writes user configuration."""
from __future__ import annotations

import os
import pwd
import stat
from dataclasses import dataclass
from pathlib import Path

from . import config, envs, modes, paths, services, tailscale
from .envs import EnvSpec


@dataclass
class Check:
    name: str
    status: str        # ok | warn | fail | info
    detail: str
    remedy: str = ""


_MODE_DESC = {
    modes.HOST_SINGLE: "whole env delegates to blauncher --single-user "
                       "(host processes, one uid)",
    modes.HOST_MULTI: "whole env delegates to blauncher --multi-user "
                      "(host processes, isolated OS accounts)",
    modes.DOCKER_MULTI: "docker services via compose; host windows via "
                        "blauncher",
}


def _invoking_home() -> Path:
    """From the account database, not $HOME — the Docker VM share
    boundary is the real home (same rule as bsec)."""
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except KeyError:
        return paths.home().resolve()


def _voice_file_check(spec: EnvSpec, mode: str | None) -> Check:
    """The <env>.config.yaml file — a host env tolerates it missing
    (the voice window merges defaults); docker-multi keeps it a failure
    because the seeded layout expects both files."""
    f = spec.voice_config
    e = spec.name
    if f.is_file():
        return Check("config file", "ok", str(f))
    if mode in (modes.HOST_SINGLE, modes.HOST_MULTI):
        return Check("config file", "warn",
                     f"missing {f} — the voice window falls back to "
                     "defaults",
                     f"bdocker -e {e} init   (writes both seeded files)")
    return Check("config file", "fail", f"missing {f}",
                 f"bdocker -e {e} init   (seeds Docker-first configs; never overwrites)")


def static_checks(spec: EnvSpec) -> list[Check]:
    out: list[Check] = []
    e = spec.name
    if spec.agent_config.is_file():
        out.append(Check("config file", "ok", str(spec.agent_config)))
    else:
        out.append(Check("config file", "fail",
                         f"missing {spec.agent_config}",
                         f"bdocker -e {e} init   (seeds the docker-multi "
                         f"shape; `bsec init --env {e}` seeds the host "
                         "stack — pick the env's mode)"))
        out.append(_voice_file_check(spec, None))
        return out
    try:
        cfg = config.load(spec.agent_config)
    except ValueError as err:
        out.append(Check("config parse", "fail", str(err),
                         f"fix the YAML syntax in {spec.agent_config}"))
        return out
    if cfg is None:
        out.append(_voice_file_check(spec, None))
        return out

    try:
        mode = modes.resolve_mode(cfg)
    except ValueError as err:
        out.append(Check("env mode", "fail", str(err),
                         f"fix agent.env_mode in {spec.agent_config}"))
        out.append(_voice_file_check(spec, None))
        return out
    out.append(_voice_file_check(spec, mode))
    out.append(Check("env mode", "ok", f"{mode} — {_MODE_DESC[mode]}"))

    for var, want in (("BLUEDIRECTOR_ENV", e), ("BSEC_AGENT_CONFIG", str(spec.agent_config))):
        have = os.environ.get(var)
        if have and have != want:
            out.append(Check("environment", "warn",
                             f"${var}={have} disagrees with the selected env ({want}); "
                             "bdocker overrides it for its children",
                             f"unset {var}"))

    if mode == modes.DOCKER_MULTI:
        out += _docker_multi_checks(spec, cfg)
    else:
        out += _host_checks(spec, cfg, mode)
    out += _shared_checks(spec, cfg, mode)
    return out


def _docker_multi_checks(spec: EnvSpec, cfg: dict) -> list[Check]:
    """The docker-multi config contract — docker runtimes + the
    bind-mounted secretary home."""
    out: list[Check] = []
    e = spec.name
    f = spec.agent_config
    if config.secretary_runtime(cfg) == "docker":
        out.append(Check("director runtime", "ok", "agent.secretary.runtime: docker"))
    else:
        out.append(Check("director runtime", "fail",
                         f"agent.secretary.runtime is '{config.secretary_runtime(cfg)}' — "
                         "Docker-first runs the director in a container",
                         f"set `agent.secretary.runtime: docker` in {f}"))
    if config.secagent_runtime(cfg) == "docker":
        out.append(Check("secagent runtime", "ok", "agent.secretary.user.runtime: docker"))
    else:
        out.append(Check("secagent runtime", "fail",
                         f"agent.secretary.user.runtime is '{config.secagent_runtime(cfg)}'",
                         f"set `agent.secretary.user.runtime: docker` in {f}"))

    user = config.secretary_user(cfg)
    path = user.get("path")
    if not user.get("name"):
        out.append(Check("secretary user", "fail", "agent.secretary.user.name missing",
                         f"set `agent.secretary.user.name: secretary` in {f}"))
    if not user.get("repo"):
        out.append(Check("secretary repo", "fail",
                         "agent.secretary.user.repo missing — the dockerized secagent's "
                         "provisioning needs a clone source even when the home is "
                         "already a checkout",
                         f"set `agent.secretary.user.repo: \"{path or config.default_home(e)}\"` "
                         f"(self-sourced home) or a remote in {f}"))
    if not path:
        out.append(Check("secretary home", "fail", "agent.secretary.user.path missing",
                         f"set `agent.secretary.user.path: \"{config.default_home(e)}\"` in {f}"))
    else:
        # ``~`` anchors at the named account's home (the _agent_rel
        # contract); the bind mount then still has to land inside the
        # invoking user's home — the boundary check below.
        resolved = config.resolve_user_path(
            str(user.get("name") or ""), str(path)).resolve()
        root = _invoking_home()
        if resolved != root and not resolved.is_relative_to(root):
            out.append(Check("secretary home", "fail",
                             f"{resolved} is outside {root} — the Docker VM only shares "
                             "the invoking user's home",
                             f"point agent.secretary.user.path at a directory under {root}"))
        elif spec.home_explicit and spec.home.resolve() != resolved:
            out.append(Check("secretary home", "fail",
                             f"--home {spec.home} disagrees with agent.secretary.user.path "
                             f"{resolved} (the config path is authoritative)",
                             f"drop --home, or set agent.secretary.user.path to {spec.home} in {f}"))
        else:
            out.append(Check("secretary home", "ok", str(resolved)))

    host_workers = config.host_workers(cfg)
    if host_workers:
        out.append(Check("workers", "warn",
                         f"agent_users {', '.join(host_workers)} have no runtime: docker — "
                         "Docker-first starts no host sidecar for them",
                         f"add `runtime: docker` to those agent_users in {f}"))
    workers = config.docker_workers(cfg)
    if workers:
        out.append(Check("workers", "ok", f"docker workers: {', '.join(workers)}"))
    return out


def _host_checks(spec: EnvSpec, cfg: dict, mode: str) -> list[Check]:
    """The host-mode config contract — the real delegation checks that
    replace the old 'host workers are skipped' warning."""
    out: list[Check] = []
    f = spec.agent_config
    user = config.secretary_user(cfg)
    if mode == modes.HOST_SINGLE:
        out.append(Check("accounts", "ok",
                         "one uid runs the whole env — no "
                         "agent.secretary.user / agent_users declared"))
        return out
    # host-multi — the secagent needs its own account; the broker
    # (`blue-agent serve` in the secagent window) spawns sessions as
    # the agent_users accounts through args-pinned sudoers.
    if user.get("name"):
        out.append(Check("secretary user", "ok",
                         f"agent.secretary.user.name: {user['name']}"))
    else:
        out.append(Check("secretary user", "fail",
                         "host-multi declares isolated accounts but no "
                         "agent.secretary.user — the secagent's account "
                         "is required",
                         f"declare agent.secretary.user in {f} (`bsec "
                         "user add <name> --is-secretary` provisions it), "
                         "or drop agent_users for host-single"))
    if user.get("name"):
        path = user.get("path")
        if not path:
            out.append(Check("secretary home", "fail",
                             "agent.secretary.user.path missing — the "
                             "launcher's --home needs a real dir",
                             f"set agent.secretary.user.path in {f}"))
        else:
            # ``~`` anchors at the named account's home (the
            # _agent_rel contract) — not the invoking user's.
            resolved = config.resolve_user_path(str(user["name"]), str(path))
            if resolved.is_dir():
                out.append(Check("secretary home", "ok", str(resolved)))
            else:
                out.append(Check("secretary home", "warn",
                                 f"agent.secretary.user.path resolves to "
                                 f"{resolved} — doesn't exist yet "
                                 f"(~ = the {user['name']} account's home)",
                                 "first launch expects it provisioned "
                                 "(`bsec user add` creates the account "
                                 "home)"))
    workers = config.host_workers(cfg)
    if workers:
        out.append(Check("workers", "ok",
                         f"host agent_users: {', '.join(workers)} — "
                         "sessions spawn as these OS accounts "
                         "(sudoers; `bsec user add`)"))
    return out


def _shared_checks(spec: EnvSpec, cfg: dict, mode: str) -> list[Check]:
    """Checks shared by every mode — env_services validity, the
    ``bdocker:`` block, secret-file permissions."""
    out: list[Check] = []
    f = spec.agent_config
    try:
        config.env_services(cfg)
    except ValueError as err:
        out.append(Check("env_services", "fail", str(err),
                         f"fix the env_services list in {f}"))

    block = cfg.get("bdocker") if isinstance(cfg, dict) else None
    if isinstance(block, dict):
        unknown = sorted(set(block) - set(config.BDOCKER_DEFAULTS))
        if unknown:
            out.append(Check("bdocker block", "warn", f"unknown keys: {', '.join(unknown)}",
                             f"remove them from the bdocker: block in {f} "
                             f"(known: {', '.join(config.BDOCKER_DEFAULTS)})"))
        elif mode != modes.DOCKER_MULTI:
            out.append(Check("bdocker block", "info",
                             f"bdocker:* opts are docker-multi launch "
                             f"knobs — ignored in {mode} (the launcher "
                             "boots its own service set)"))

    local_env = paths.config_dir() / "local.env"
    if local_env.is_file():
        perm = stat.S_IMODE(local_env.stat().st_mode)
        if perm & 0o077:
            out.append(Check("secrets", "warn", f"{local_env} is mode {perm:o}",
                             f"chmod 600 {local_env}"))
        else:
            out.append(Check("secrets", "ok", f"{local_env} (0600)"))
    else:
        out.append(Check("secrets", "info",
                         "no local.env — API keys come from the keeper's shared mirrors"))
    return out


def ds_static_checks(spec: EnvSpec, cfg: dict) -> list[Check]:
    """agent.env_mode: docker-single — the config file checks above,
    then the docker_single block itself. Docker-first runtime checks
    don't apply: the container IS the env."""
    out: list[Check] = []
    e, f = spec.name, spec.agent_config
    for path in (spec.agent_config, spec.voice_config):
        if path.is_file():
            out.append(Check("config file", "ok", str(path)))
        else:
            out.append(Check("config file", "fail", f"missing {path}",
                             f"bdocker -e {e} init --docker-single"))
    out.append(Check("env mode", "ok", "agent.env_mode: docker-single "
                     "(bdocker owns the fat container; host launchers refuse it)"))
    try:
        opts = config.docker_single_options(cfg)
    except ValueError as err:
        out.append(Check("docker_single block", "fail", str(err),
                         f"fix agent.docker_single in {f}"))
        return out
    out.append(Check("docker_single lanes", "ok",
                     f"inner_users={opts['inner_users']} git={opts['git']}"
                     + (f" publish={opts['publish']}" if opts['publish'] else "")))
    if opts["git"] == "shared" and not (cfg.get("agent") or {}).get("docker_single", {}).get("git_port"):
        out.append(Check("shared git port", "info",
                         "agent.docker_single.git_port unset — resolved "
                         "from the shared blue-gitserver keeper record at up"))
    # The inner env is a generated sandbox — docker runtimes on the
    # outer config are meaningless (the inner config strips them).
    for where, rt in (("agent.secretary.runtime",
                       config.secretary_runtime(cfg)),
                      ("agent.secretary.user.runtime",
                       config.secagent_runtime(cfg))):
        if rt == "docker":
            out.append(Check("stray runtime: docker", "warn",
                             f"{where}: docker — the inner env has no DinD; "
                             "the generated sandbox config drops it",
                             f"remove {where} from {f}"))
    if config.docker_workers(cfg):
        out.append(Check("stray runtime: docker", "warn",
                         f"agent_users {', '.join(config.docker_workers(cfg))} "
                         "declare runtime: docker — ignored inside the sandbox "
                         "(inner users come from agent.docker_single.{secretary,users})",
                         f"move them under agent.docker_single.users in {f}"))
    return out


def ds_live_checks(spec: EnvSpec, runner) -> list[Check]:
    """Daemon probes for a docker-single env: the host docker daemon +
    the fat container's state (inner service health is `status`/smoke's
    job)."""
    out: list[Check] = []
    e = spec.name
    name = f"blue-ds-{e}"
    ver = runner.out(["docker", "info", "--format", "{{.ServerVersion}}"])
    if ver:
        out.append(Check("docker", "ok", f"daemon reachable ({ver})"))
    else:
        out.append(Check("docker", "fail", "daemon unreachable",
                         "colima start (macOS) / start dockerd — docker-single "
                         "envs need a host-side daemon"))
        return out
    img = runner.out(["docker", "image", "inspect", "-f", "{{.Id}}",
                      "blue-docker-single"])
    if img:
        out.append(Check("image", "ok", "blue-docker-single built"))
    else:
        out.append(Check("image", "info",
                         "blue-docker-single not built yet — "
                         f"bdocker -e {e} up builds it"))
    state = runner.out(["docker", "inspect", "-f", "{{.State.Status}}", name])
    if state == "running":
        pub = runner.out(["docker", "port", name, "5177/tcp"]) or ""
        pub = pub.rsplit("->", 1)[-1].strip() if "->" in pub else ""
        out.append(Check("container", "ok",
                         f"{name} running" + (f", web on {pub}" if pub else "")))
    elif state:
        out.append(Check("container", "warn", f"{name} is {state}",
                         f"bdocker -e {e} down && bdocker -e {e} up"))
    else:
        out.append(Check("container", "info", f"{name} absent"))
    return out


def live_checks(stack) -> list[Check]:
    """Daemon-dependent checks. ``stack`` is a lifecycle.Stack."""
    from .lifecycle import StackError

    out: list[Check] = []
    spec = stack.spec
    e = spec.name
    r = stack.runner

    docker_ok = r.run(["docker", "info", "--format", "{{.ServerVersion}}"],
                      mutating=False).returncode == 0
    if docker_ok:
        out.append(Check("docker", "ok", f"daemon reachable (context {stack.docker_context()})"))
        if r.run(["docker", "compose", "version"], mutating=False).returncode == 0 \
                or r.run(["docker-compose", "version"], mutating=False).returncode == 0:
            out.append(Check("compose", "ok", "available"))
        else:
            out.append(Check("compose", "fail", "neither `docker compose` nor `docker-compose`",
                             "install the Compose plugin (brew install docker-compose / "
                             "docker-compose-v2)"))
    else:
        out.append(Check("docker", "fail", "daemon unreachable",
                         "colima start (macOS) / start dockerd, then retry"))

    host, kport = stack.keeper.address()
    if stack.keeper.reachable():
        out.append(Check("port keeper", "ok",
                         f"{host}:{kport} ({stack.probe.ownership(kport)})"))
    else:
        out.append(Check("port keeper", "fail", f"unreachable on {host}:{kport}",
                         "ask the keeper's owner to start it, or as owner: bdocker -s pk"))
        return out

    try:
        ports = stack.ports()
        out.append(Check("keeper roles", "ok",
                         ", ".join(f"{k}={v}" for k, v in sorted(ports.items()))))
    except StackError as err:
        out.append(Check("keeper roles", "fail", str(err).splitlines()[0],
                         "check the keeper's blue-secretary group template"))
        return out
    seen: dict[int, str] = {}
    for role, port in ports.items():
        if port in seen:
            out.append(Check("port clash", "fail",
                             f"{role} and {seen[port]} both map to {port}",
                             "fix the -p overrides or the keeper records"))
        seen[port] = role

    # The gitserver is an external shared service — probe its keeper
    # port, never docker inspect (it may live in a foreign daemon).
    git_port = stack.port("gitserver")
    if git_port and stack.probe.ssh_banner(git_port):
        out.append(Check("gitserver", "ok",
                         f"ssh answers on keeper port 127.0.0.1:{git_port}"))
    elif git_port and stack.probe.port_in_use(git_port):
        out.append(Check("gitserver", "fail",
                         f"keeper port {git_port} held by a non-ssh listener "
                         f"({stack.probe.ownership(git_port)})",
                         "free the port or remap the blue-gitserver keeper role"))
    else:
        out.append(Check("gitserver", "warn",
                         f"no ssh answer on keeper port {git_port or 'unresolved'}",
                         "bsec gitserver up   (in the infra owner's checkout)"))

    if docker_ok:
        expected_image = {"director": "blue-director", "secagent": "blue-agent",
                          "workers": "blue-agent"}
        for key in ("secagent", "director", "workers"):
            if not stack.participates(key):
                continue
            for name in stack.containers(key):
                state = stack.container_state(name)
                port = stack.expected_container_port(key, name)
                if state != "running":
                    if port and stack.probe.port_in_use(port):
                        out.append(Check("port fight", "fail",
                                         f"{key} container {name} is {state or 'absent'} but "
                                         f"127.0.0.1:{port} is held by another process "
                                         f"({stack.probe.ownership(port)})",
                                         f"stop the host process (host launcher: bdirector -{e} -k "
                                         f"{services.BY_KEY[key].alias}) then bdocker -e {e}"))
                    else:
                        out.append(Check(key, "info", f"{name} {state or 'absent'}"))
                    continue
                image = r.out(["docker", "inspect", "-f", "{{.Config.Image}}", name]) or ""
                want = expected_image[key]
                if image.split(":")[0] != want:
                    out.append(Check(f"{key} image", "warn", f"{name} runs {image}, expected {want}",
                                     f"bdocker -e {e} -b {services.BY_KEY[key].alias}"))
                if port:
                    published = r.out(["docker", "port", name]) or ""
                    if f":{port}" not in published:
                        out.append(Check(f"{key} port", "fail",
                                         f"{name} does not publish keeper port {port} "
                                         f"({published or 'nothing published'})",
                                         f"bdocker -e {e} -r env   (recreates from the current render)"))
                    else:
                        out.append(Check(key, "ok", f"{name} running on {port}"))
                if key == "secagent":
                    mounts = r.out(["docker", "inspect", "-f",
                                    "{{range .Mounts}}{{.Source}} {{end}}", name]) or ""
                    if str(spec.home) not in mounts.split():
                        out.append(Check("secagent mount", "warn",
                                         f"{name} does not bind-mount {spec.home}",
                                         f"bdocker -e {e} -r env"))

    rec = envs.last_up(e)
    if rec is not None:
        compose = spec.compose_dir / "compose.yaml"
        if not compose.is_file():
            out.append(Check("compose render", "warn", f"{compose} missing",
                             f"bdocker -e {e}   (re-renders via bsec docker up)"))
        if rec.get("config_sha") != envs.config_fingerprint(spec):
            out.append(Check("config drift", "fail",
                             "config changed since the last successful up — running "
                             "containers carry the old render",
                             f"bdocker -e {e} -r env"))
        else:
            out.append(Check("config drift", "ok", "render matches the current config"))

    out += _tailnet_checks(e, stack.opts.ts_port, r, stack.probe)

    for key in ("pkeeper", "stt"):
        port = kport if key == "pkeeper" else int(ports.get("stt-server") or 0)
        if port and stack.probe.http_ok(port, services.BY_KEY[key].health):
            owner = stack.probe.ownership(port)
            if owner != "mine":
                who = ("another user" if owner == "foreign"
                       else "a process this user cannot inspect (another user's)")
                out.append(Check(f"shared {key}", "info",
                                 f"reusing healthy {key} on {port}, owned by {who}"))
    return out


def _tailnet_checks(e: str, ts_port: str, runner, probes) -> list[Check]:
    """The env's Tailscale Serve publication — CLI presence plus the
    serve mounts on the env's https port (same for every mode)."""
    out: list[Check] = []
    if not ts_port:
        out.append(Check("tailnet", "info",
                         "env not published (no tailnet https port)"))
        return out
    ts = tailscale.cli()
    if not ts:
        out.append(Check("tailnet", "fail",
                         f"env expects publish on :{ts_port} but no "
                         "tailscale CLI resolves",
                         "install/log in to Tailscale, or bring the env up with --no-tailscale"))
        return out
    status = runner.out([ts, "serve", "status"])
    if status is None:
        out.append(Check("tailnet", "warn",
                         f"tailscaled unreachable — can't verify :{ts_port} mounts"))
    elif tailscale.mounts(status, ts_port):
        out.append(Check("tailnet", "ok",
                         f"serve mounts published on :{ts_port}"))
    else:
        out.append(Check("tailnet", "warn",
                         f"no serve mounts on :{ts_port}",
                         f"bdocker -e {e} -s tail   (republish)"))
    return out


def host_live_checks(host) -> list[Check]:
    """Daemon probes for a host-mode env (a hostenv.HostStack) —
    keeper, ports, the gitserver, drift and the tailnet. There is no
    docker requirement: every service is a host process."""
    from .lifecycle import StackError

    out: list[Check] = []
    spec = host.spec
    e = spec.name

    khost, kport = host.keeper.address()
    if host.keeper.reachable():
        out.append(Check("port keeper", "ok",
                         f"{khost}:{kport} ({host.probe.ownership(kport)})"))
    else:
        out.append(Check("port keeper", "fail", f"unreachable on {khost}:{kport}",
                         "ask the keeper's owner to start it, or as owner: bdocker -s pk"))
        return out

    try:
        ports = host.ports()
        out.append(Check("keeper roles", "ok",
                         ", ".join(f"{k}={v}" for k, v in sorted(ports.items()))))
    except StackError as err:
        out.append(Check("keeper roles", "fail", str(err).splitlines()[0],
                         "check the keeper's blue-secretary group template"))
        return out
    seen: dict[int, str] = {}
    for role, port in ports.items():
        if port in seen:
            out.append(Check("port clash", "fail",
                             f"{role} and {seen[port]} both map to {port}",
                             "fix the -p overrides or the keeper records"))
        seen[port] = role

    git_port = host.keeper.resolve("shared", "blue-gitserver")
    if git_port and host.probe.ssh_banner(git_port):
        out.append(Check("gitserver", "ok",
                         f"ssh answers on keeper port 127.0.0.1:{git_port}"))
    elif git_port and host.probe.port_in_use(git_port):
        out.append(Check("gitserver", "fail",
                         f"keeper port {git_port} held by a non-ssh listener "
                         f"({host.probe.ownership(git_port)})",
                         "free the port or remap the blue-gitserver keeper role"))
    else:
        out.append(Check("gitserver", "warn",
                         f"no ssh answer on keeper port {git_port or 'unresolved'}",
                         "bsec gitserver up   (in the infra owner's checkout)"))

    rec = envs.last_up(e)
    if rec is not None:
        if rec.get("config_sha") != envs.config_fingerprint(spec):
            out.append(Check("config drift", "fail",
                             "config changed since the last successful up — "
                             "windows still carry the old launch",
                             f"bdocker -e {e} -r env"))
        else:
            out.append(Check("config drift", "ok",
                             "matches the last up"))

    out += _tailnet_checks(e, host.opts.ts_port, host.runner, host.probe)

    for key in ("pkeeper", "stt"):
        port = kport if key == "pkeeper" else int(ports.get("stt-server") or 0)
        if port and host.probe.http_ok(port, services.BY_KEY[key].health):
            owner = host.probe.ownership(port)
            if owner != "mine":
                who = ("another user" if owner == "foreign"
                       else "a process this user cannot inspect (another user's)")
                out.append(Check(f"shared {key}", "info",
                                 f"reusing healthy {key} on {port}, owned by {who}"))
    return out


def report(checks: list[Check]) -> int:
    rc = 0
    for c in checks:
        tag = {"ok": "ok  ", "warn": "WARN", "fail": "FAIL", "info": "info"}[c.status]
        print(f"{tag} {c.name}: {c.detail}")
        if c.remedy and c.status in ("warn", "fail"):
            print(f"     → {c.remedy}")
        if c.status == "fail":
            rc = 1
    return rc


def blocking(checks: list[Check]) -> list[Check]:
    return [c for c in checks if c.status == "fail"]
