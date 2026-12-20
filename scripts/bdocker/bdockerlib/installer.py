"""scripts/bdocker/install — Docker-first bootstrap. Stdlib only: it runs
before the repo venv exists.

Idempotent and sudo-free: links are refreshed, configs are seeded only
when absent (never overwritten), `uv sync` is re-run. It never creates
OS users or provisions host-multi hosts.

    install            install / refresh
    install --check    verify prerequisites + layout; exit 1 on breakage
    install --web      also `npm ci` the web client
    install --env X    seed an extra custom env (repeatable) besides dev/beta
"""
from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from . import config, paths

FIXED_ENVS = ("dev", "beta")


class Report:
    def __init__(self):
        self.failed = False

    def ok(self, msg):
        print(f"ok   {msg}")

    def warn(self, msg, remedy=""):
        print(f"WARN {msg}")
        if remedy:
            print(f"     → {remedy}")

    def fail(self, msg, remedy=""):
        self.failed = True
        print(f"FAIL {msg}", flush=True)
        if remedy:
            print(f"     → {remedy}", flush=True)


def _run(argv, cwd=None, capture=True, timeout=None):
    try:
        return subprocess.run(argv, cwd=cwd, text=True, capture_output=capture,
                              timeout=timeout)
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 127, "", f"{argv[0]}: not found")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"{argv[0]}: timed out")


def check_prereqs(rep: Report, *, web: bool) -> None:
    for cmd, remedy in (
        ("uv", "install uv: https://docs.astral.sh/uv/ (brew install uv)"),
        ("git", "install git (xcode-select --install / apt install git)"),
    ):
        if shutil.which(cmd):
            rep.ok(f"{cmd} found")
        else:
            rep.fail(f"missing required command: {cmd}", remedy)
    is_mac = platform.system() == "Darwin"
    if not shutil.which("docker"):
        rep.fail("missing required command: docker",
                 "brew install colima docker docker-compose && colima start"
                 if is_mac else "install docker.io + docker-compose-v2 and add yourself to the docker group")
    else:
        compose = (_run(["docker", "compose", "version"]).returncode == 0
                   or (shutil.which("docker-compose") is not None
                       and _run(["docker-compose", "version"]).returncode == 0))
        if compose:
            rep.ok("docker compose available")
        else:
            rep.fail("docker found without compose",
                     "brew install docker-compose" if is_mac else "install docker-compose-v2")
        info = _run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=20)
        if info.returncode == 0:
            ctx = _run(["docker", "context", "show"]).stdout.strip() or "default"
            rep.ok(f"docker daemon reachable (server {info.stdout.strip()}, context {ctx})")
        else:
            rep.warn("docker daemon unreachable — needed at launch, not install",
                     _docker_remedy(is_mac))
    if web:
        if shutil.which("node") and shutil.which("npm"):
            v = _run(["node", "-e",
                      'const [a,b]=process.versions.node.split(".").map(Number);'
                      'process.exit((a===20&&b>=19)||(a===22&&b>=12)||a>22?0:1)'])
            if v.returncode == 0:
                rep.ok("node/npm found (20.19+ or 22.12+)")
            else:
                rep.fail("node too old for the web client", "install Node.js 20.19+ or 22.12+")
        else:
            rep.fail("node/npm missing (web client enabled)",
                     "install Node.js 20.19+ or 22.12+, or pass --no-web")
    if paths.keeper_client().is_file():
        rep.ok("vendored Port Keeper HTTP client found")
    else:
        rep.fail("vendored Port Keeper client missing",
                 f"restore {paths.keeper_client()} in the checkout")


def _docker_remedy(is_mac: bool) -> str:
    if not is_mac:
        return "sudo systemctl start docker (or ask an admin); check `docker context show`"
    ctx = _run(["docker", "context", "show"]).stdout.strip()
    if ctx.startswith("colima") or (ctx in ("", "default") and shutil.which("colima")):
        profile = "default" if ctx in ("", "colima") else ctx.removeprefix("colima-")
        start = f"colima start {'' if profile == 'default' else profile}".rstrip()
        return start + ("" if ctx.startswith("colima") else " && docker context use colima")
    if ctx == "desktop-linux":
        return "open Docker Desktop"
    return f"start the daemon behind docker context '{ctx or 'default'}' (docker context ls)"


def step_sync(rep: Report) -> None:
    print(">> uv sync (repo .venv)")
    r = _run(["uv", "sync"], cwd=str(paths.REPO), capture=False)
    if r.returncode != 0:
        rep.fail("uv sync failed", f"cd {paths.REPO} && uv sync")


def link_target() -> Path:
    return paths.BDOCKER_DIR / "bdocker"


def step_link(rep: Report) -> None:
    link = paths.bin_dir() / "bdocker"
    link.parent.mkdir(parents=True, exist_ok=True)
    target = link_target()
    if link.exists() and not link.is_symlink():
        rep.fail(f"{link} exists and is not a symlink — not replaced",
                 f"move it aside, then re-run {paths.BDOCKER_DIR / 'install'}")
        return
    if link.is_symlink() and os.readlink(link) == str(target):
        rep.ok(f"bdocker -> {target}")
        return
    tmp = link.with_name(".bdocker.tmp")
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(target)
    os.replace(tmp, link)
    rep.ok(f"linked bdocker -> {target}")


def step_seed(rep: Report, env_names) -> None:
    for env in env_names:
        for path, created in config.seed(env):
            rep.ok(f"{'seeded' if created else 'kept'} {path}")


def step_web(rep: Report) -> None:
    print(">> npm ci (blueclient)")
    r = _run(["npm", "ci"], cwd=str(paths.REPO / "blueclient"), capture=False)
    if r.returncode != 0:
        rep.fail("npm ci failed", f"cd {paths.REPO / 'blueclient'} && npm ci")


def doctor_report(rep: Report, env_names, *, strict: bool) -> None:
    """Static config doctor per env, through the venv (PyYAML)."""
    py = paths.REPO / ".venv" / "bin" / "python"
    if not py.exists():
        rep.fail(".venv missing", f"cd {paths.REPO} && uv sync")
        return
    for env in env_names:
        r = _run([str(py), str(link_target()), "-e", env, "doctor", "--static"],
                 capture=True)
        lines = [l for l in (r.stdout + r.stderr).splitlines() if l.strip()]
        problems = [l for l in lines if l.startswith(("FAIL", "WARN", "     →"))]
        if r.returncode == 0 and not problems:
            rep.ok(f"{env}: configuration ready for Docker-first launch")
            continue
        print(f"== {env} ==")
        for l in problems or lines:
            print(f"  {l}")
        if r.returncode != 0:
            if strict:
                rep.failed = True
            else:
                print(f"  (fix the above, then: bdocker -e {env} doctor)")


def check_layout(rep: Report, env_names, *, web: bool) -> None:
    link = paths.bin_dir() / "bdocker"
    if link.is_symlink() and Path(os.path.realpath(link)) == link_target().resolve():
        rep.ok(f"{link} -> {link_target()}")
    else:
        rep.fail(f"{link} missing or not pointing at {link_target()}",
                 f"{paths.BDOCKER_DIR / 'install'}")
    if (paths.REPO / ".venv" / "bin" / "python").exists():
        rep.ok(".venv present")
    else:
        rep.fail(".venv missing", f"cd {paths.REPO} && uv sync")
    for env in env_names:
        for f in paths.env_config_files(env):
            if f.is_file():
                rep.ok(str(f))
            else:
                rep.fail(f"missing {f}", f"{paths.BDOCKER_DIR / 'install'}  (or bdocker -e {env} init)")
    vite = paths.REPO / "blueclient" / "node_modules" / ".bin" / "vite"
    if vite.exists():
        rep.ok("blueclient dependencies installed")
    elif web:
        rep.fail("blueclient dependencies missing", f"{paths.BDOCKER_DIR / 'install'} --web")
    else:
        rep.warn("blueclient dependencies missing (the host web client needs them)",
                 f"{paths.BDOCKER_DIR / 'install'} --web")


def warn_path() -> None:
    if str(paths.bin_dir()) not in os.environ.get("PATH", "").split(":"):
        print(f"WARN {paths.bin_dir()} is not on PATH — add it to run `bdocker`")


NEXT_STEPS = """
Done. Docker-first install (no sudo, no OS accounts).
  1. Review {cfg}/dev.agent_config.yaml (and beta.*) — the secretary agent
     (devin|claude) and agent.runner.projects_paths. Optional keys go in
     {cfg}/local.env (chmod 600).
  2. Smoke test:   bdocker -e dev --echo        (agent-free director)
     Status:       bdocker -e dev -S
     Doctor:       bdocker -e dev doctor
     Stop:         bdocker -e dev -k env
  3. Throwaway env: bdocker env up --ttl 24h   (release: bdocker env down)
The host launchers (scripts/install, bdirector) keep working; `blue env`
and the deprecated `bdev` alias route here too.
"""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="install", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", "-c", action="store_true",
                    help="verify prerequisites + layout; exit 1 on breakage")
    web = ap.add_mutually_exclusive_group()
    web.add_argument("--web", dest="web", action="store_true", default=None,
                     help="install web client deps (npm ci)")
    web.add_argument("--no-web", dest="web", action="store_false",
                     help="host web client not used here")
    ap.add_argument("--env", action="append", default=[], metavar="NAME",
                    help="seed an additional env besides dev/beta (repeatable)")
    args = ap.parse_args(argv)

    env_names = list(dict.fromkeys([*FIXED_ENVS, *args.env]))
    for e in args.env:
        if not e.replace("_", "").replace("-", "").isalnum() or not e[:1].isalpha() \
                or e.startswith("dev-"):
            print(f"install: invalid --env {e!r} (dev-<hex> names are keeper-owned)",
                  file=sys.stderr)
            return 2
    rep = Report()
    print("== prerequisites ==")
    check_prereqs(rep, web=args.web is not False)
    if args.check:
        print("== layout ==")
        check_layout(rep, env_names, web=bool(args.web))
        print("== configuration ==")
        doctor_report(rep, env_names, strict=True)
        warn_path()
        return 1 if rep.failed else 0

    if rep.failed and not (shutil.which("uv") and shutil.which("git")):
        print("install: fix the missing prerequisites above, then re-run", file=sys.stderr)
        return 1
    prereq_failed, rep.failed = rep.failed, False
    print("== install ==")
    step_sync(rep)
    step_link(rep)
    step_seed(rep, env_names)
    if args.web:
        step_web(rep)
    print("== configuration ==")
    doctor_report(rep, env_names, strict=False)
    warn_path()
    if rep.failed or prereq_failed:
        print("\ninstall: completed with problems — see FAIL lines above "
              f"(re-check: {paths.BDOCKER_DIR / 'install'} --check)", file=sys.stderr)
        return 1
    print(NEXT_STEPS.format(cfg=paths.config_dir()))
    return 0
