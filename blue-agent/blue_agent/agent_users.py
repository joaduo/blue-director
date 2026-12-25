"""Agent-user isolation: config model, home lookup, lifecycle scripts.

blue-director resolves `agent_config.yaml` and passes the
`agent_users` + `agent_user_setup_scripts` subtrees to `BlueBroker`.
This module parses them into dataclasses, maps a session `cwd` back to
``(agent_user, project)``, resolves agent home dirs per platform, and
runs the lifecycle scripts with the env-var contract.

Script path resolution (decided):

- absolute path        → used as-is
- ``~/...``            → caller-home-relative (custom override)
- bare path (default)  → ``<blue-agent repo>/<value>`` — the canonical
  implementations ship inside this package's repo and stay stable.
"""
import asyncio
import logging
import os
import pwd
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("blue_agent.agent_users")

REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class LifecycleScripts:
    setup_user: str | None = None
    setup_project: str | None = None
    setup_plan: str | None = None
    teardown_plan: str | None = None
    # Not a dispatch step — consumed by `bsec project add` to mint the
    # canonical repo; lives here so the same `setup_scripts` maps and
    # override precedence (project > user > config) apply.
    setup_new_project: str | None = None

    def get(self, step: str) -> str | None:
        return getattr(self, step, None)


# Lifecycle script keys, in execution order — used for parsing
# `setup_scripts` maps and for per-key override resolution.
# (`setup_new_project` is out-of-band: only `bsec project add` runs it,
# never the broker.)
LIFECYCLE_STEPS = (
    "setup_user",
    "setup_project",
    "setup_plan",
    "teardown_plan",
    "setup_new_project",
)


# Project kinds with broker-level semantics. "secretary-home" marks a
# live workspace (the secretary's home clone): dirty by design, so the
# clean-checkout gate never probes it.
KIND_SECRETARY_HOME = "secretary-home"


@dataclass(frozen=True)
class AgentProject:
    name: str
    repo: str
    # Checkout target for setup_project when no plan slug is in play —
    # the home's env branch ("dev", "beta") for secretary-home clones.
    branch: str | None = None
    kind: str | None = None
    setup_scripts: LifecycleScripts | None = None


@dataclass(frozen=True)
class AgentUser:
    name: str
    # Projects root, relative to the agent user's home ("~/projects")
    # or absolute. "~" always means the AGENT's home, not the caller's.
    path: str
    projects: dict[str, AgentProject]
    setup_scripts: LifecycleScripts | None = None
    # "docker" — this user's whole agent stack runs inside its own
    # long-lived container (sidecar reachable at ``sidecar_url``);
    # ``path`` is then interpreted in the CONTAINER's filesystem.
    # Anything else/None — the host agent-user model.
    runtime: str | None = None
    sidecar_url: str | None = None


@dataclass(frozen=True)
class AgentUsersConfig:
    users: dict[str, AgentUser]
    scripts: LifecycleScripts = field(default_factory=LifecycleScripts)
    # Real devin binary path for wrapped spawns; None → platform default.
    devin_path: str | None = None
    # Real claude binary path for wrapped spawns; None → shared
    # libexec install (default_claude_path).
    claude_path: str | None = None
    # Real opencode binary path for wrapped spawns; None →
    # default_opencode_path (the agent user's ~/.opencode/bin install).
    opencode_path: str | None = None

    @classmethod
    def from_mapping(
        cls,
        agent_users: dict[str, Any] | None,
        scripts: dict[str, Any] | None = None,
        *,
        devin_path: str | None = None,
        claude_path: str | None = None,
        opencode_path: str | None = None,
    ) -> "AgentUsersConfig | None":
        """Parse the raw `agent_config.yaml` subtrees. Returns None when
        no agent users are configured (legacy single-user mode)."""
        if not agent_users:
            return None
        users: dict[str, AgentUser] = {}
        for name, spec in agent_users.items():
            spec = spec or {}
            projects = {
                pname: AgentProject(
                    name=pname,
                    repo=(pspec or {}).get("repo", ""),
                    branch=(pspec or {}).get("branch"),
                    kind=(pspec or {}).get("kind"),
                    setup_scripts=_scripts_from_map(
                        (pspec or {}).get("setup_scripts")
                    ),
                )
                for pname, pspec in (spec.get("projects") or {}).items()
            }
            users[name] = AgentUser(
                name=name,
                path=spec.get("path") or "~/projects",
                projects=projects,
                setup_scripts=_scripts_from_map(spec.get("setup_scripts")),
                runtime=spec.get("runtime"),
                sidecar_url=spec.get("sidecar_url"),
            )
        return cls(
            users=users,
            scripts=_scripts_from_map(scripts) or LifecycleScripts(),
            devin_path=devin_path,
            claude_path=claude_path,
            opencode_path=opencode_path,
        )


def _scripts_from_map(script_map: dict[str, Any] | None) -> LifecycleScripts | None:
    """Parse a `setup_scripts` map into LifecycleScripts; None when the
    map is absent or empty."""
    if not script_map:
        return None
    return LifecycleScripts(
        **{step: script_map.get(step) for step in LIFECYCLE_STEPS}
    )


def merge_scripts(*layers: LifecycleScripts | None) -> LifecycleScripts:
    """Per-key override resolution, least specific first — pass
    (config, user, project) so the project wins each set key."""
    merged: dict[str, str | None] = {step: None for step in LIFECYCLE_STEPS}
    for layer in layers:
        if layer is None:
            continue
        for step in LIFECYCLE_STEPS:
            value = layer.get(step)
            if value is not None:
                merged[step] = value
    return LifecycleScripts(**merged)


# -- platform adapters ---------------------------------------------------------


def agent_home(user: str) -> str | None:
    """Home directory of any local account. `pwd.getpwnam` works for
    other users on macOS (DirectoryService) and Linux; platform
    commands are the fallback."""
    try:
        return pwd.getpwnam(user).pw_dir
    except KeyError:
        pass
    try:
        if sys.platform == "darwin":
            out = subprocess.run(
                ["dscl", ".", "-read", f"/Users/{user}", "NFSHomeDirectory"],
                capture_output=True, text=True, timeout=10,
            )
            for line in out.stdout.splitlines():
                if ":" in line:
                    return line.split(":", 1)[1].strip() or None
        else:
            out = subprocess.run(
                ["getent", "passwd", user],
                capture_output=True, text=True, timeout=10,
            )
            if out.returncode == 0 and ":" in out.stdout:
                return out.stdout.strip().split(":")[5] or None
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("agent_home(%s) lookup failed: %s", user, e)
    return None


def projects_root(user: AgentUser, home: str) -> Path:
    """Agent user's projects root. ``user.path`` absolute → as-is;
    ``~/...`` or relative → under the AGENT's home (``~`` never means
    the caller's)."""
    p = Path(user.path)
    if p.is_absolute():
        return p
    rel = user.path[2:] if user.path.startswith("~/") else user.path
    return Path(home) / rel


def resolve_script_path(value: str) -> Path:
    """Config value -> filesystem path (see module docstring)."""
    p = Path(value).expanduser()
    if p.is_absolute():
        return p
    if value.startswith("~/"):
        return Path.home() / value[2:]
    return REPO_ROOT / value


def script_exists(value: str) -> bool:
    return resolve_script_path(value).is_file()


# -- devin binary ---------------------------------------------------------------

DARWIN_DEVIN_PATH = (
    "/Applications/Devin.app/Contents/Resources/app/extensions/"
    "windsurf/devin/bin/devin"
)


def default_devin_path(agent_user: str | None = None) -> str:
    """Real devin binary for wrapped spawns.

    macOS: the Devin.app binary is system-wide — same path for every
    user. Linux: per-user install under the agent's home. Explicit
    config/env overrides are applied by the caller."""
    if sys.platform == "darwin" and os.path.exists(DARWIN_DEVIN_PATH):
        return DARWIN_DEVIN_PATH
    # Same-user spawns (no agent_user) run as the caller — "the agent's
    # home" is this process' own home.
    home = agent_home(agent_user) if agent_user else str(Path.home())
    if home:
        candidate = Path(home) / ".local" / "bin" / "devin"
        if candidate.exists():
            return str(candidate)
    return "devin"  # PATH lookup fallback


# -- claude binary ---------------------------------------------------------------
#
# Root-owned helpers installed by `bsec user add` into libexec:
# - CLAUDE_LIBEXEC_DIR: the shared dir.
# - CLAUDE_RUNAS_SHIM: spawned by the claude-agent-sdk as `cli_path`;
#   re-execs the real claude binary under the agent user via sudo.
# - CLAUDE_ACP_WRAPPER: runs as the agent user; normalizes the env then
#   `exec`s the real binary (same template as the devin-acp wrapper).
# - CLAUDE_AUTH_PROBE: runs as the agent user; reports whether claude
#   auth is configured (env key / ~/.claude credentials).
# - CLAUDE_LIBEXEC_BIN: the shared claude binary — the SDK bundles the
#   CLI, so one copy serves every agent user (installed by bsec).
CLAUDE_LIBEXEC_DIR = "/usr/local/libexec/blue-agent"
CLAUDE_RUNAS_SHIM = f"{CLAUDE_LIBEXEC_DIR}/claude-sdk-runas"
CLAUDE_ACP_WRAPPER = f"{CLAUDE_LIBEXEC_DIR}/claude-acp"
CLAUDE_AUTH_PROBE = f"{CLAUDE_LIBEXEC_DIR}/claude-auth-check"
CLAUDE_LIBEXEC_BIN = f"{CLAUDE_LIBEXEC_DIR}/claude"


def default_claude_path(agent_user: str | None = None) -> str:
    """Real claude binary for wrapped spawns.

    The claude-agent-sdk bundles the CLI, so no per-user install is
    needed — a single shared binary lives in bsec-managed libexec,
    reachable by every agent user. A per-user ``~/.local/bin/claude``
    is the documented fallback; an explicit ``claude_path`` config
    wins over both (applied by the caller)."""
    if Path(CLAUDE_LIBEXEC_BIN).exists():
        return CLAUDE_LIBEXEC_BIN
    home = agent_home(agent_user) if agent_user else str(Path.home())
    if home:
        candidate = Path(home) / ".local" / "bin" / "claude"
        if candidate.exists():
            return str(candidate)
    return "claude"  # PATH lookup fallback


# -- opencode binary ---------------------------------------------------------------
#
# OpenCode installs per user (`curl -fsSL https://opencode.ai/install | bash`
# lands at ~/.opencode/bin/opencode, symlinked from ~/.local/bin). There is
# no bundled SDK binary to share, but `bsec user add` can still stage one
# shared copy in libexec so every agent user gets a root-owned binary.
OPENCODE_LIBEXEC_BIN = f"{CLAUDE_LIBEXEC_DIR}/opencode"


def default_opencode_path(agent_user: str | None = None) -> str:
    """Real opencode binary for wrapped spawns.

    The canonical install location is the AGENT's ``~/.opencode/bin``
    (the official installer target — non-login spawns don't see the
    user's PATH), then the shared bsec libexec copy, then
    ``~/.local/bin``. An explicit ``opencode_path`` config wins over
    all three (applied by the caller)."""
    # Same-user spawns (no agent_user) run as the caller — "the agent's
    # home" is this process' own home. ``~/.opencode/bin`` never lands
    # on PATH, so the lookup can't rely on the fallback alone.
    home = agent_home(agent_user) if agent_user else str(Path.home())
    if home:
        for rel in (".opencode/bin/opencode", ".local/bin/opencode"):
            candidate = Path(home) / rel
            if candidate.exists():
                return str(candidate)
    if Path(OPENCODE_LIBEXEC_BIN).exists():
        return OPENCODE_LIBEXEC_BIN
    return "opencode"  # PATH lookup fallback


# -- lifecycle script runner -----------------------------------------------------


class LifecycleRunner:
    """Runs the four lifecycle scripts as the CALLER (the main user),
    the agent user. Non-zero exit raises `LifecycleError` — fail closed.
    """

    def __init__(self, scripts: LifecycleScripts):
        self.scripts = scripts

    async def run(
        self,
        step: str,
        env: dict[str, str],
        *,
        cwd: str | None = None,
        scripts: LifecycleScripts | None = None,
    ) -> dict[str, Any]:
        # `scripts` is the merged per-session view (project > user >
        # config); self.scripts is the config-level fallback.
        value = (scripts or self.scripts).get(step)
        if not value:
            return {"step": step, "skipped": "not configured"}
        path = resolve_script_path(value)
        if not path.is_file():
            raise LifecycleError(
                f"{step} script not found: {path}",
                details={
                    "code": "lifecycle_failed",
                    "step": step,
                    "script": str(path),
                    "rc": None,
                    "stderr_tail": "",
                    "stdout_tail": "",
                    "message": f"{step} script not found: {path}",
                },
            )
        proc = await asyncio.create_subprocess_exec(
            "bash", str(path),
            env={**os.environ, **env},
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        stdout = out.decode(errors="replace")
        stderr = err.decode(errors="replace")
        result = {
            "step": step,
            "script": str(path),
            "rc": proc.returncode,
            "stdout": stdout[-4000:],
            "stderr": stderr[-4000:],
        }
        log.info(
            "lifecycle %s rc=%s script=%s", step, proc.returncode, path
        )
        if proc.returncode != 0:
            message = (
                f"{step} failed rc={proc.returncode}: "
                f"{stderr.strip()[-500:] or stdout.strip()[-500:]}"
            )
            raise LifecycleError(
                message,
                details={
                    "code": "lifecycle_failed",
                    "step": step,
                    "script": str(path),
                    "rc": proc.returncode,
                    "stderr_tail": stderr[-2000:],
                    "stdout_tail": stdout[-2000:],
                    "message": message,
                },
            )
        return result


class LifecycleError(RuntimeError):
    """Lifecycle script failure with a structured `details` payload —
    the API turns it into the `detail` body so callers (secretary) get
    step/script/rc/tails, not just prose."""

    def __init__(self, message: str, details: dict | None = None):
        self.details = details or {}
        super().__init__(message)


# -- git safe.directory registration ---------------------------------------------
#
# Checkouts/worktrees are orchestrator-owned (group-shared), so git
# refuses to run in them as the agent user ("dubious ownership").
# `safe.directory` is only honored from protected config (system,
# global, command line) — never the repo's own config — so each
# checkout gets an explicit entry in the AGENT's ~/.gitconfig.
#
# The write runs AS the agent through a root-owned, sudoers-pinned
# helper (installed by `bsec user add`, see bsec/users.py) that
# re-derives HOME, so the entry can never land in the caller's
# gitconfig. Git only matches the WORKTREE path against
# safe.directory (verified: registering just the shared source repo
# does not unlock its linked worktrees), so one entry per checkout.
#
# Modes (env BLUE_AGENT_GIT_SAFE_DIRECTORY):
#   paths (default) — one realpath entry per provisioned checkout
#   all             — a single `*` entry: zero bookkeeping, but git
#                     then trusts every repo on the box for that user
#   off             — never touch the agent's gitconfig

SAFE_DIR_HELPER = "/usr/local/libexec/blue-agent/git-safe-directory"
SAFE_DIR_ENV = "BLUE_AGENT_GIT_SAFE_DIRECTORY"
SAFE_DIR_MODES = ("paths", "all", "off")
SAFE_DIR_STEP = "git_safe_directory"


def safe_directory_mode() -> str:
    raw = (os.environ.get(SAFE_DIR_ENV) or "paths").strip().lower()
    if raw not in SAFE_DIR_MODES:
        log.warning(
            "%s=%r invalid (expected %s) — using 'paths'",
            SAFE_DIR_ENV, raw, "|".join(SAFE_DIR_MODES),
        )
        return "paths"
    return raw


def _current_user() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, OSError):
        return ""


def _runas_cwd(user: str) -> str | None:
    """Neutral cwd for `sudo -u <user>` spawns: the agent's home,
    then /tmp, then /. Without it the child inherits the broker's
    cwd — a private dir the agent can't traverse makes getcwd fail
    inside the child (git does it unconditionally) before any work."""
    for cand in (agent_home(user), "/tmp", "/"):
        if cand and os.path.isdir(cand) and os.access(cand, os.X_OK):
            return cand
    return None


async def register_safe_directories(
    user: str, paths: list[str]
) -> dict[str, Any]:
    """Register ``paths`` as git safe.directory for ``user``, as that
    user. Never raises — a failure only means the agent will hit
    git's ownership error, so it's reported, not fatal.

    Result keys: ``step``, ``status`` (registered|skipped|failed),
    ``paths`` and, when not registered, ``reason``."""
    out: dict[str, Any] = {"step": SAFE_DIR_STEP, "paths": []}
    mode = safe_directory_mode()
    if mode == "off":
        return {**out, "status": "skipped", "reason": f"{SAFE_DIR_ENV}=off"}
    if user == _current_user():
        # Break-glass self-user: the caller owns its own checkouts.
        return {**out, "status": "skipped", "reason": "self-user"}
    if mode == "all":
        entries = ["*"]
    else:
        entries = []
        for p in paths:
            real = os.path.realpath(p)
            if os.path.isdir(real) and real not in entries:
                entries.append(real)
        if not entries:
            return {**out, "status": "skipped", "reason": "no checkout dirs"}
    out["paths"] = entries
    helper = SAFE_DIR_HELPER
    if not os.path.isfile(helper):
        return {
            **out,
            "status": "failed",
            "reason": (
                f"helper missing ({helper}) — run "
                f"`bsec user doctor {user} --fix`"
            ),
        }
    try:
        proc = await asyncio.create_subprocess_exec(
            "sudo", "-n", "-u", user, helper, "add", *entries,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=_runas_cwd(user),
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), 30)
    except (OSError, asyncio.TimeoutError) as e:
        return {**out, "status": "failed", "reason": f"helper spawn: {e}"}
    out["rc"] = proc.returncode
    out["stdout"] = stdout.decode(errors="replace")[-2000:]
    if proc.returncode != 0:
        err = stderr.decode(errors="replace").strip()
        hint = (
            f" — regenerate sudoers (`bsec user doctor {user} --fix`)"
            if "password is required" in err
            else ""
        )
        return {
            **out,
            "status": "failed",
            "reason": (err[-500:] or f"rc={proc.returncode}") + hint,
        }
    log.info("git safe.directory registered for %s: %s", user, entries)
    return {**out, "status": "registered"}
